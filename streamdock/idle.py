"""How long mouse and keyboard have been left alone, for dimming the dock.

Run as `python3 -m streamdock.idle` this prints that time in milliseconds, line after
line, until its output is closed. The daemon keeps it as a child process: Xlib ends the
process that uses it when the X server goes away, and that must not be the daemon.

Sources: the X screen saver extension (any X11 desktop); under Wayland the compositor's
ext-idle-notify-v1 protocol (KDE, Sway, Hyprland, niri, COSMIC, labwc, ...); and the idle
monitor of GNOME Shell or Cinnamon on the session bus.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import re
import select
import socket
import struct
import subprocess
import sys
import time

QUIET = 1.0     # seconds between looks while the computer is in use
WATCH = 0.25    # ... and once it has been left alone, so that it is noticed fast when that ends
ALONE = 20.0    # seconds without input after which WATCH applies
PATIENCE = 6.0  # seconds a source that worked may fail before this gives up; the daemon
#                 stops believing the last word after 10 (IDLE_STALE)
MONITORS = ("org.gnome.Mutter.IdleMonitor", "org.cinnamon.Muffin.IdleMonitor")
_REPLY = re.compile(r"^t (\d+)\s*$")


class IdleError(Exception):
    pass


class _Info(ctypes.Structure):      # XScreenSaverInfo
    _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int), ("kind", ctypes.c_int),
                ("til_or_since", ctypes.c_ulong), ("idle", ctypes.c_ulong),
                ("event_mask", ctypes.c_ulong)]


def x11_reader():
    """A function giving the idle time in ms from the X server. Raises IdleError."""
    if not os.environ.get("DISPLAY"):
        raise IdleError("no X display")
    try:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        xss = ctypes.CDLL(ctypes.util.find_library("Xss") or "libXss.so.1")
    except OSError as e:
        raise IdleError(f"libXss is not installed ({e})") from None
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    xss.XScreenSaverQueryExtension.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
                                               ctypes.POINTER(ctypes.c_int)]
    xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(_Info)
    xss.XScreenSaverQueryInfo.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_Info)]
    display = x11.XOpenDisplay(None)
    if not display:
        raise IdleError("cannot open the X display")
    a, b = ctypes.c_int(), ctypes.c_int()
    if not xss.XScreenSaverQueryExtension(display, ctypes.byref(a), ctypes.byref(b)):
        raise IdleError("the X server has no screen saver extension")
    info = xss.XScreenSaverAllocInfo()
    if not info:
        raise IdleError("out of memory")
    root = x11.XDefaultRootWindow(display)

    def read() -> int:
        if not xss.XScreenSaverQueryInfo(display, root, info):
            raise IdleError("the X server did not answer")
        return int(info.contents.idle)
    read()
    return read


def _ask(name: str) -> int:
    path = "/" + name.replace(".", "/") + "/Core"
    try:
        r = subprocess.run(["busctl", "--user", "call", name, path, name, "GetIdletime"],
                           capture_output=True, text=True, timeout=3, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        raise IdleError(f"busctl: {e}") from None
    m = _REPLY.match(r.stdout)
    if r.returncode or not m:
        raise IdleError((r.stderr or r.stdout).strip() or f"busctl failed ({r.returncode})")
    return int(m.group(1))


def bus_reader():
    """A function giving the idle time in ms from the desktop shell. Raises IdleError."""
    for name in MONITORS:
        try:
            _ask(name)
        except IdleError:
            continue
        return lambda: _ask(name)
    raise IdleError("no idle monitor on the session bus")


class Wayland:
    """A minimal Wayland client that asks the compositor to say when the seat goes idle."""
    NOTIFIER = "ext_idle_notifier_v1"
    AFTER = 1000        # ms without input after which the compositor calls the seat idle

    def __init__(self):
        name = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
        base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.buf = b""
        self.globals: dict[str, tuple[int, int]] = {}   # interface -> (name, version), the first
        self.synced = False
        self.idle_at: float | None = None       # monotonic time the seat went idle
        try:
            self.sock.settimeout(3)
            self.sock.connect(name if os.path.isabs(name) else os.path.join(base, name))
            self._send(1, 1, struct.pack("=I", 2))          # wl_display.get_registry -> 2
            self._send(1, 0, struct.pack("=I", 3))          # wl_display.sync -> 3
            deadline = time.monotonic() + 3
            while not self.synced:                          # the list of globals has arrived
                self._pump(max(0.0, deadline - time.monotonic()), wait=True)
            if self.NOTIFIER not in self.globals or "wl_seat" not in self.globals:
                raise IdleError("the compositor does not offer ext-idle-notify")
            self._bind("wl_seat", 4, 1)
            # From version 2 there is get_input_idle_notification (2), which goes by mouse and
            # keyboard alone. get_idle_notification (1) also stays quiet while a program, such
            # as a video player, asks the compositor not to blank the screen.
            self.version = min(self.globals[self.NOTIFIER][1], 2)
            self._bind(self.NOTIFIER, 5, self.version)
            self._send(5, self.version, struct.pack("=III", 6, self.AFTER, 4))  # new id, ms, seat
            self.synced = False
            self._send(1, 0, struct.pack("=I", 7))          # sync: errors show up now
            deadline = time.monotonic() + 3
            while not self.synced:
                self._pump(max(0.0, deadline - time.monotonic()), wait=True)
        except OSError as e:
            self.sock.close()
            raise IdleError(f"Wayland: {e}") from None
        except IdleError:
            self.sock.close()
            raise

    def _send(self, obj: int, opcode: int, args: bytes) -> None:
        self.sock.sendall(struct.pack("=II", obj, (8 + len(args)) << 16 | opcode) + args)

    def _bind(self, interface: str, new_id: int, version: int) -> None:
        text = interface.encode() + b"\0"
        text += b"\0" * (-len(text) % 4)
        self._send(2, 0, struct.pack("=II", self.globals[interface][0], len(interface) + 1) + text
                   + struct.pack("=II", version, new_id))   # wl_registry.bind

    @staticmethod
    def _string(data: bytes, at: int) -> str:
        n, = struct.unpack_from("=I", data, at)
        return data[at + 4:at + 4 + max(0, n - 1)].decode("utf-8", "replace")

    def _pump(self, timeout: float, wait: bool = False) -> None:
        """Take in what the compositor sent. With wait, time running out is an error."""
        while True:
            ready = select.select([self.sock], [], [], timeout)[0]
            if not ready:
                if wait:
                    raise IdleError("the Wayland compositor did not answer")
                return
            data = self.sock.recv(4096)
            if not data:
                raise IdleError("the Wayland compositor went away")
            self.buf += data
            while len(self.buf) >= 8:
                obj, word = struct.unpack_from("=II", self.buf)
                size, opcode = word >> 16, word & 0xFFFF
                if size < 8:
                    raise IdleError("bad message from the Wayland compositor")
                if len(self.buf) < size:
                    break
                body, self.buf = self.buf[8:size], self.buf[size:]
                self._event(obj, opcode, body)
            if wait:
                return
            timeout = 0

    def _event(self, obj: int, opcode: int, body: bytes) -> None:
        try:
            if obj == 1 and opcode == 0:                    # wl_display.error
                raise IdleError(f"Wayland error: {self._string(body, 8)}")
            if obj == 2 and opcode == 0:                    # wl_registry.global
                name, = struct.unpack_from("=I", body)
                version, = struct.unpack_from("=I", body, len(body) - 4)
                self.globals.setdefault(self._string(body, 4), (name, max(1, version)))
            elif obj in (3, 7) and opcode == 0:             # wl_callback.done
                self.synced = True
            elif obj == 6:                                  # idled / resumed
                self.idle_at = time.monotonic() if opcode == 0 else None
        except struct.error:
            raise IdleError("bad message from the Wayland compositor") from None

    def read(self) -> int:
        try:
            self._pump(0)
        except OSError as e:
            raise IdleError(f"Wayland: {e}") from None
        if self.idle_at is None:
            return 0
        return self.AFTER + int((time.monotonic() - self.idle_at) * 1000)


def wayland_reader():
    """A function giving the idle time in ms from the Wayland compositor. Raises IdleError."""
    return Wayland().read


def reader():
    """The source that fits this session. Raises IdleError when there is none."""
    wayland = (os.environ.get("WAYLAND_DISPLAY")
               or os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland")
    # under Wayland the X server only hears of input to the X programs: do not ask it
    errors = []
    for source in (wayland_reader, bus_reader) if wayland else (x11_reader, bus_reader):
        try:
            return source()
        except IdleError as e:
            errors.append(str(e))
    raise IdleError("; ".join(errors))


def main() -> int:
    try:
        read = reader()
    except IdleError as e:
        print(f"error: {e}", flush=True)
        return 3
    ms, failing = 0, None
    try:
        while True:
            try:
                ms = read()
            except IdleError as e:
                # one slow answer of a busy desktop is no reason to give up
                failing = failing or time.monotonic()
                if time.monotonic() - failing > PATIENCE:
                    print(f"error: {e}", flush=True)
                    return 3
            else:
                failing = None
                print(ms, flush=True)
            time.sleep(WATCH if ms >= ALONE * 1000 else QUIET)
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    finally:
        try:                    # a closed pipe must not make noise when Python flushes at exit
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
