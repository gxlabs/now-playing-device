#!/usr/bin/env python3
"""macOS menu bar app that bridges now-playing data to the ESP32 display.

Reads now-playing state via the bundled MediaRemoteAdapter.framework, loaded
in-process by `/usr/bin/python3` (a `com.apple.*`-signed binary — macOS 15.4+
only authorizes the private MediaRemote framework for callers with that
bundle id, so the bundled py2app Python can't talk to it directly). Auto-
detects the ESP32 over USB, pushes JSON state + RGB565 artwork, and forwards
touch commands back as media controls.
"""
import base64
import inspect
import io
import json
import os
import re
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import AppKit
import objc
import rumps
import serial
from serial.tools import list_ports
from Foundation import NSBundle
from PIL import Image, ImageDraw

# Artwork side length, in pixels. The device declares its own in the handshake
# (240 for the XIAO round display, 412 for the Waveshare 1.46"); this is the
# fallback for firmware old enough not to say.
DEFAULT_ART_SIZE = 240
PYTHON = "/usr/bin/python3"

# After this long with no actual playback (rate > 0), report `playing: false`
# to the device so it shows "Nothing playing" and its idle timer dims the
# screen. Keeps a forgotten paused track from sitting on screen indefinitely.
RECENT_PLAY_TIMEOUT_S = 5 * 60

# Cap on how long a single write may block. Without it a device that stops
# draining USB (mid-reboot, wedged) hangs the write forever while holding
# port_lock, freezing both the heartbeat and the main-thread tick. A full
# 412x412 artwork frame takes well under a second at USB full speed.
WRITE_TIMEOUT_S = 5

# How many ticks (1s apart) to keep re-fetching a new track's artwork before
# giving up on it. Covers the window where MediaRemote has published the new
# track's metadata but not yet its artwork.
ART_FETCH_ATTEMPTS = 8

# ── Now-playing adapter ───────────────────────────────────────────

_HERE = Path(__file__).parent
_RP = os.environ.get("RESOURCEPATH")
for _b in (Path(_RP) if _RP else None, _HERE):
    if _b and (_b / "vendor" / "mediaremote-adapter").is_dir():
        _ADAPTER = _b / "vendor" / "mediaremote-adapter"
        break
else:
    raise RuntimeError("vendor/mediaremote-adapter not found")

FRAMEWORK = str(_ADAPTER / "Frameworks" / "MediaRemoteAdapter.framework")


def _adapter_helper():
    """Loaded into /usr/bin/python3 via inspect.getsource + `-c` (the bundled
    py2app Python isn't `com.apple.*`-signed so its MediaRemote reads come
    back empty). Receives args via sys.argv: FRAMEWORK_PATH OP [params...]."""
    import ctypes, os, sys
    fw = sys.argv[1]
    op = sys.argv[2]
    lib = ctypes.CDLL(fw + "/" + os.path.basename(fw).removesuffix(".framework"))
    if op == "get":
        for o in sys.argv[3:]:
            if o.startswith("--"):
                k, _, v = o[2:].partition("=")
                os.environ["MEDIAREMOTEADAPTER_OPTION_" + k.replace("-", "_")] = v
        lib.adapter_get_env()
    elif op == "send":
        lib.adapter_send.argtypes = [ctypes.c_int]
        lib.adapter_send(int(sys.argv[3]))
    elif op == "seek":
        lib.adapter_seek.argtypes = [ctypes.c_long]
        lib.adapter_seek(int(sys.argv[3]))


_HELPER_SRC = inspect.getsource(_adapter_helper) + f"\n{_adapter_helper.__name__}()\n"

# MRMediaRemoteCommand enum values
COMMANDS = {"play": 0, "pause": 1, "toggle": 2, "next": 4, "previous": 5}


# py2app sets PYTHONHOME/PYTHONPATH/DYLD_FRAMEWORK_PATH on its bundled Python;
# inheriting them into /usr/bin/python3 breaks its stdlib lookup. Strip them.
_CLEAN_ENV = {
    k: v for k, v in os.environ.items()
    if not k.startswith(("PYTHON", "DYLD_", "_PYI_"))
}


def _adapter(*args, timeout=3) -> bytes:
    return subprocess.run(
        [PYTHON, "-c", _HELPER_SRC, FRAMEWORK, *args],
        capture_output=True, timeout=timeout, env=_CLEAN_ENV,
    ).stdout


def _live_elapsed(p: dict) -> float:
    """Extrapolate current elapsed from MediaRemote's snapshot. The daemon
    only refreshes elapsedTime on play/pause/seek/track-change — during
    steady playback we have to advance it ourselves using the snapshot's
    timestamp + playback rate. Without this the device would see a frozen
    elapsed and continually reset its local interpolation."""
    snapshot = float(p.get("elapsedTimeMicros", 0)) / 1_000_000.0
    ts = float(p.get("timestampEpochMicros", 0)) / 1_000_000.0
    rate = float(p.get("playbackRate") or 0.0)
    if ts <= 0:
        return snapshot
    elapsed = snapshot + (time.time() - ts) * rate
    duration = float(p.get("durationMicros", 0)) / 1_000_000.0
    if duration > 0:
        elapsed = max(0.0, min(duration, elapsed))
    return elapsed


def _payload(with_artwork: bool = False) -> dict:
    args = ["get", "--micros"]
    if not with_artwork:
        args.append("--no-artwork")
    out = _adapter(*args)
    if not out.strip():
        return {}
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return {}
    # The adapter emits a bare JSON `null` when there's no now-playing item —
    # not just when playback is stopped, but for a moment between tracks while
    # the next one loads. `json.loads` turns that into None, and every caller
    # here goes straight on to `.get()`, so let it through and the track-change
    # tick dies with AttributeError exactly when artwork is due to be sent.
    return data if isinstance(data, dict) else {}


def get_info() -> dict:
    p = _payload(with_artwork=False)
    title = p.get("title")
    if not title:
        return {"playing": False, "trackId": "", "artworkId": ""}

    duration = float(p.get("durationMicros", 0)) / 1_000_000.0
    rate = float(p.get("playbackRate") or 0.0)
    uid = p.get("uniqueIdentifier")
    track_id = str(uid) if uid is not None else f"{p.get('artist','')}|{title}"
    elapsed = _live_elapsed(p)

    # `playing` on the wire means "has track loaded" — the firmware uses it
    # to decide whether to show the controls overlay vs the idle screen.
    # Actual play-vs-pause state is driven by `playbackRate` (0 = paused).
    return {
        "playing": True,
        "title": title,
        "artist": p.get("artist") or "",
        "album": p.get("album") or "",
        "duration": duration,
        "elapsed": elapsed,
        "playbackRate": rate,
        "bundleId": p.get("bundleIdentifier") or "",
        "trackId": track_id,
        "artworkId": str(p.get("contentItemIdentifier") or ""),
    }


def get_artwork_bytes() -> bytes | None:
    data = _payload(with_artwork=True).get("artworkData")
    if not data:
        return None
    try:
        return base64.b64decode(data)
    except Exception:
        return None


def send_command(action: str) -> bool:
    code = COMMANDS.get(action)
    if code is None:
        return False
    _adapter("send", str(code))
    return True


# ── Launch at login (SMAppService.mainApp, macOS 13+) ────────────

# Loaded dynamically rather than as a build-time dep — avoids pulling
# pyobjc-framework-ServiceManagement into the bundled py2app wheel set.
try:
    _sm_bundle = NSBundle.bundleWithPath_(
        "/System/Library/Frameworks/ServiceManagement.framework"
    )
    if _sm_bundle and _sm_bundle.load():
        SMAppService = objc.lookUpClass("SMAppService")
    else:
        SMAppService = None
except Exception:
    SMAppService = None

SM_STATUS_ENABLED = 1  # SMAppServiceStatusEnabled


def _login_service():
    return SMAppService.mainAppService() if SMAppService else None


def login_enabled() -> bool:
    svc = _login_service()
    return svc is not None and svc.status() == SM_STATUS_ENABLED


def set_login_enabled(enabled: bool) -> bool:
    svc = _login_service()
    if svc is None:
        return False
    try:
        if enabled:
            ok, _err = svc.registerAndReturnError_(None)
        else:
            ok, _err = svc.unregisterAndReturnError_(None)
        return bool(ok)
    except Exception:
        return False


# ── Menu bar icon (circle with check or cross) ────────────────────

def _make_icon(connected: bool) -> str:
    """Generate a 22x22 template icon: thick circle + check (connected) or cross."""
    sz = 44  # 2x for retina
    img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    color = (255, 255, 255, 255) if connected else (160, 160, 160, 220)
    stroke = 4
    pad = 3
    d.ellipse([pad, pad, sz - pad - 1, sz - pad - 1], outline=color, width=stroke)

    cx, cy = sz // 2, sz // 2
    if connected:
        # Checkmark — two segments
        d.line([(cx - 8, cy + 1), (cx - 2, cy + 7)], fill=color, width=stroke)
        d.line([(cx - 2, cy + 7), (cx + 9, cy - 5)], fill=color, width=stroke)
    else:
        # Cross
        d.line([(cx - 7, cy - 7), (cx + 7, cy + 7)], fill=color, width=stroke)
        d.line([(cx - 7, cy + 7), (cx + 7, cy - 7)], fill=color, width=stroke)

    path = tempfile.mktemp(suffix=".png")
    img.save(path)
    return path


_icon_connected = None
_icon_disconnected = None


def get_icon(connected: bool) -> str:
    global _icon_connected, _icon_disconnected
    if connected:
        if _icon_connected is None:
            _icon_connected = _make_icon(True)
        return _icon_connected
    else:
        if _icon_disconnected is None:
            _icon_disconnected = _make_icon(False)
        return _icon_disconnected


# ── Serial helpers ────────────────────────────────────────────────

# Per-byte lookup tables for the RGB565 pack: hi = rrrrrggg, lo = gggbbbbb.
# Doing it this way keeps every step (translate, the big-int OR, the strided
# slice assignment) inside C — a per-pixel Python loop costs the better part of
# a second at 412x412.
_T_R_HI = bytes((v & 0xF8) for v in range(256))
_T_G_HI = bytes((v >> 5) for v in range(256))
_T_G_LO = bytes(((v << 3) & 0xE0) for v in range(256))
_T_B_LO = bytes((v >> 3) for v in range(256))


def jpeg_to_rgb565(jpeg_bytes: bytes, size: int) -> bytes:
    img = Image.open(io.BytesIO(jpeg_bytes))
    img = img.resize((size, size), Image.LANCZOS)
    if img.mode != "RGB":
        img = img.convert("RGB")
    r, g, b = (c.tobytes() for c in img.split())
    n = size * size

    hi = (int.from_bytes(r.translate(_T_R_HI), "big")
          | int.from_bytes(g.translate(_T_G_HI), "big")).to_bytes(n, "big")
    lo = (int.from_bytes(g.translate(_T_G_LO), "big")
          | int.from_bytes(b.translate(_T_B_LO), "big")).to_bytes(n, "big")

    out = bytearray(n * 2)
    out[0::2] = lo   # little-endian RGB565, as the firmware expects
    out[1::2] = hi
    return bytes(out)


def send_state(port, info, lock):
    data = json.dumps(info, separators=(",", ":")).encode()
    with lock:
        port.write(b"\x01" + struct.pack(">H", len(data)) + data)


def send_artwork(port, rgb565, lock):
    with lock:
        port.write(b"\x02" + struct.pack(">I", len(rgb565)) + rgb565)


def send_heartbeat(port, lock):
    with lock:
        port.write(b"\x03")


# "NP:ACK" from older firmware, "NP:ACK:412" from firmware that sizes its own
# artwork. Boot-time log chatter can share the buffer, hence the search.
_ACK_RE = re.compile(rb"NP:ACK(?::(\d+))?")


# Both boards talk over the ESP32's built-in USB Serial/JTAG controller, whose
# descriptor is fixed in silicon: Espressif's vendor ID and the "USB JTAG/serial
# debug unit" product ID. Only ports with that ID are probed, so the app never
# opens or writes to anyone else's serial device. The ping still decides,
# because any other ESP32 dev board on USB Serial/JTAG has the same ID.
ESPRESSIF_VID = 0x303A
USB_SERIAL_JTAG_PID = 0x1001


def _candidate_ports():
    return [
        p.device for p in list_ports.comports()
        if p.vid == ESPRESSIF_VID and p.pid == USB_SERIAL_JTAG_PID
        and p.device.startswith("/dev/cu.")
    ]


def find_device():
    """Return (path, art_size) for the first device that answers, else None."""
    for path in _candidate_ports():
        try:
            port = serial.Serial(
                path, 115200, timeout=0.5, write_timeout=WRITE_TIMEOUT_S
            )
            port.reset_input_buffer()
            port.write(b"\x00")
            time.sleep(0.2)
            resp = port.read(port.in_waiting or 32)
            port.close()
            m = _ACK_RE.search(resp)
            if m:
                return path, int(m.group(1)) if m.group(1) else DEFAULT_ART_SIZE
        except Exception:
            pass
    return None


def read_commands(port):
    buf = b""
    while port.is_open:
        try:
            chunk = port.read(port.in_waiting or 1)
        except Exception:
            return
        if not chunk:
            continue
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            text = line.decode("utf-8", errors="ignore").strip()
            if text.startswith("CMD:"):
                send_command(text[4:])


# ── App ───────────────────────────────────────────────────────────

class NowPlayingBridge(rumps.App):
    def __init__(self):
        super().__init__("", icon=get_icon(False), quit_button="Quit")
        self.port = None
        self.port_path = None
        self.art_size = DEFAULT_ART_SIZE
        self.port_lock = threading.Lock()
        self.reader_thread = None
        self.heartbeat_thread = None
        self.last_art_id = ""
        self._art_attempt_id = ""   # artworkId currently being retried
        self._art_attempts = 0
        self._last_played_ts = 0.0  # monotonic time of last rate > 0 observation
        self._was_connected = False
        self._port_item = rumps.MenuItem("No device")
        self._track_item = rumps.MenuItem("Nothing playing")
        self._hide_item = rumps.MenuItem("Hide", callback=self._hide_icon)
        menu = [
            self._port_item,
            None,
            self._track_item,
            None,
        ]
        if SMAppService is not None:
            self._login_item = rumps.MenuItem(
                "Launch at login", callback=self._toggle_login
            )
            self._login_item.state = login_enabled()
            menu += [self._login_item, None]
        else:
            self._login_item = None
        menu += [self._hide_item, None]
        self.menu = menu
        self._hidden_icon = self._make_blank_icon()
        self._real_icon_connected = get_icon(True)
        self._real_icon_disconnected = get_icon(False)
        self._icon_hidden = False

    @staticmethod
    def _make_blank_icon():
        # 1×1 transparent PNG — collapses the status item to its minimum width
        # so the icon visually disappears until the user relaunches the app.
        img = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
        path = tempfile.mktemp(suffix=".png")
        img.save(path)
        return path

    def _toggle_login(self, sender):
        set_login_enabled(not bool(sender.state))
        sender.state = login_enabled()

    def _hide_icon(self, _):
        # Remove the NSStatusItem entirely so the menu bar slot disappears.
        # The serial bridge keeps running in the background; user must relaunch
        # the app to bring the icon back.
        self._icon_hidden = True
        AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(
            self._nsapp.nsstatusitem
        )

    @rumps.timer(1)
    def tick(self, _):
        # Auto-connect
        connected = self.port is not None and self.port.is_open
        if not connected:
            self._connect()
            connected = self.port is not None

        # Update menu bar UI on state change (skipped while hidden)
        if not self._icon_hidden:
            if connected != self._was_connected:
                self.icon = get_icon(connected)
                self._was_connected = connected
            self._port_item.title = self.port_path if connected else "No device"

        if not connected:
            if not self._icon_hidden:
                self._track_item.title = "Disconnected"
            return

        try:
            info = get_info()
        except Exception:
            return

        if info.get("playing") and float(info.get("playbackRate") or 0) > 0:
            self._last_played_ts = time.monotonic()
        elif time.monotonic() - self._last_played_ts > RECENT_PLAY_TIMEOUT_S:
            # Nothing has actually played for a while — drop the (likely paused
            # or stale) track so the device idles out.
            info = {"playing": False, "trackId": "", "artworkId": ""}

        if not self._icon_hidden:
            if info.get("playing"):
                title = info.get("title", "")
                artist = info.get("artist", "")
                self._track_item.title = f"{title} — {artist}" if artist else title
            else:
                self._track_item.title = "Nothing playing"

        # Send to device
        try:
            send_state(self.port, info, self.port_lock)

            # `last_art_id` means "the artwork the device is actually showing",
            # so it only advances once a frame has gone out. A fetch that comes
            # back empty (MediaRemote hasn't loaded the new track's art yet)
            # then simply retries on the next tick instead of marking the track
            # done and leaving the previous album art on screen for good.
            art_id = info.get("artworkId", "")
            if art_id and art_id != self.last_art_id:
                if art_id != self._art_attempt_id:
                    self._art_attempt_id = art_id
                    self._art_attempts = 0
                # Bounded, so a track that genuinely has no artwork stops
                # costing an adapter subprocess every second.
                if self._art_attempts < ART_FETCH_ATTEMPTS:
                    self._art_attempts += 1
                    rgb565 = self._artwork_frame()
                    if rgb565:
                        send_artwork(self.port, rgb565, self.port_lock)
                        self.last_art_id = art_id
        except Exception:
            self._disconnect()

    def _artwork_frame(self) -> bytes | None:
        # Kept apart from the serial writes: artwork that fails to fetch or
        # decode is a problem with that track, not with the device, and must
        # not tear down a working connection.
        try:
            jpeg = get_artwork_bytes()
            return jpeg_to_rgb565(jpeg, self.art_size) if jpeg else None
        except Exception:
            return None

    def _disconnect(self):
        # Close the port, not just forget it. A port left open keeps its
        # reader thread alive, and that thread swallows the NP:ACK reply to
        # find_device's next ping on the same path, so the app never
        # reconnects until it is restarted.
        port, self.port, self.port_path = self.port, None, None
        self.last_art_id = ""
        self._art_attempt_id = ""
        if port is not None:
            try:
                port.close()
            except Exception:
                pass

    def _connect(self):
        found = find_device()
        if not found:
            return
        path, art_size = found
        try:
            self.port = serial.Serial(
                path, 115200, timeout=0.1, write_timeout=WRITE_TIMEOUT_S
            )
            self.port_path = path
            self.art_size = art_size
            self.reader_thread = threading.Thread(
                target=read_commands, args=(self.port,), daemon=True
            )
            self.reader_thread.start()
            self.heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop, daemon=True
            )
            self.heartbeat_thread.start()
        except Exception:
            self.port = None
            self.port_path = None

    def _heartbeat_loop(self):
        # Independent of the main tick — keeps the device's disconnect
        # watchdog quiet even when MediaRemote queries stall and tick
        # falls behind.
        port = self.port
        while port is self.port and port is not None and port.is_open:
            try:
                send_heartbeat(port, self.port_lock)
            except Exception:
                return
            time.sleep(1.0)


if __name__ == "__main__":
    NowPlayingBridge().run()
