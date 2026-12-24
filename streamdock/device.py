"""Userspace driver for the Mirabox Stream Dock 293S (USB 5548:6670) over hidraw.

Protocol summary (512-byte vendor HID reports, no report IDs):
  host -> device:  "CRT\\0\\0" + VERB + args, zero padded to 512 bytes
  device -> host:  "ACK\\0\\0OK\\0\\0" + key id (byte 9) + state (byte 10)

Only the commands in this module are ever sent. Firmware/boot-logo commands
exist on this hardware and can brick it; they are deliberately not implemented.
"""
from __future__ import annotations

import contextlib
import fcntl
import glob
import io
import os
import select
import threading
import time
from typing import Callable, Optional

VENDOR_ID = 0x5548
PRODUCT_ID = 0x6670

ROWS, COLS = 3, 5
KEY_COUNT = ROWS * COLS          # pressable LCD keys, logical index 0..14 row-major
STRIP_COUNT = 3                  # display-only slots, logical index 15..17
SLOT_COUNT = KEY_COUNT + STRIP_COUNT
KEY_SIZE = 85                    # px, keys
STRIP_SIZE = 80                  # px, display-only slots

PACKET = 512
_PREFIX = b"CRT\x00\x00"
JPEG_TARGET = 9000               # vendor software keeps key JPEGs under this
JPEG_MAX = 10240


class StreamDockError(Exception):
    pass


def slot_to_id(slot: int) -> int:
    """Logical slot (0..14 row-major from top-left, 15..17 strip) -> protocol id."""
    if 0 <= slot < KEY_COUNT:
        row, col = divmod(slot, COLS)
        return (COLS - 1 - col) * ROWS + row + 1
    if KEY_COUNT <= slot < SLOT_COUNT:
        return slot + 1
    raise ValueError(f"slot {slot} out of range 0..{SLOT_COUNT - 1}")


def id_to_slot(kid: int) -> Optional[int]:
    if 1 <= kid <= KEY_COUNT:
        col = COLS - 1 - (kid - 1) // ROWS
        row = (kid - 1) % ROWS
        return row * COLS + col
    if KEY_COUNT < kid <= SLOT_COUNT:
        return kid - 1
    return None


def find_devices() -> list[str]:
    """Return /dev/hidrawN paths of all attached Stream Docks."""
    want = f"HID_ID=0003:{VENDOR_ID:08X}:{PRODUCT_ID:08X}"
    found = []
    for uevent in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
        try:
            with open(uevent) as f:
                if want in f.read().upper().replace("HID_ID=", "HID_ID="):
                    found.append("/dev/" + uevent.split("/")[4])
        except OSError:
            pass
    return found


def encode_image(img, size: int = KEY_SIZE, target: int = 0) -> bytes:
    """PIL image -> JPEG bytes in the orientation/format the panel expects."""
    from PIL import Image

    img = img.convert("RGB")
    if img.size != (size, size):
        img = img.resize((size, size), Image.LANCZOS)
    img = img.rotate(90, expand=True)  # panel is mounted rotated; 90 deg CCW
    img.info = {}  # no comment/EXIF/ICC segments in the upload
    data = b""
    for quality in (100, 95, 90, 85, 80, 70, 60, 50, 40):
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality, subsampling=2,
                 progressive=False, optimize=False)
        data = buf.getvalue()
        if len(data) <= (target or JPEG_TARGET):
            return data
    if len(data) > JPEG_MAX:
        raise StreamDockError("image does not compress below the device limit")
    return data


class StreamDock:
    """One Stream Dock. Thread-safe; key callbacks run on the reader thread."""

    def __init__(self, path: Optional[str] = None, heartbeat: float = 10.0):
        if path is None:
            devs = find_devices()
            if not devs:
                raise StreamDockError("no Stream Dock (5548:6670) found")
            path = devs[0]
        self.path = path
        try:
            self._fd = os.open(path, os.O_RDWR)
        except PermissionError as e:
            raise StreamDockError(
                f"no permission for {path}; install udev/60-streamdock.rules "
                "and replug the device") from e
        except OSError as e:
            raise StreamDockError(f"cannot open {path}: {e}") from e
        self._wlock = threading.RLock()
        self._closed = threading.Event()
        self._wake_r, self._wake_w = os.pipe()
        self._held: set[int] = set()
        self._heartbeat = heartbeat
        self.on_key: Optional[Callable[[int, bool], None]] = None
        self.on_disconnect: Optional[Callable[[], None]] = None
        self.raw_hook: Optional[Callable[[bytes], None]] = None
        self._threads: list[threading.Thread] = []

    # ---- lifecycle -------------------------------------------------------
    def start(self, brightness: int = 60, clear: bool = True,
              passive: bool = False) -> None:
        """Wake the panel and start the reader/heartbeat threads.

        With passive=True nothing is written to the device: only key events
        are read (use it next to a running daemon).
        """
        if not passive:
            self.wake()
            self.set_brightness(brightness)
            if clear:
                self.clear()
                self.refresh()
        for target in (self._read_loop,) if passive else (self._read_loop,
                                                          self._heartbeat_loop):
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)

    def close(self, blank: bool = True) -> None:
        if self._closed.is_set():
            return
        if blank:
            try:
                self.clear()
                self.refresh()
                self._cmd(b"CLE", b"\x00\x00DC")
            except (OSError, StreamDockError):
                pass
        self._closed.set()
        os.write(self._wake_w, b"x")
        me = threading.current_thread()
        for t in self._threads:
            if t is not me:
                t.join(timeout=2)
        for fd in (self._fd, self._wake_r, self._wake_w):
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---- raw I/O ---------------------------------------------------------
    def _tx(self, payload: bytes) -> None:
        if len(payload) > PACKET:
            raise ValueError("payload too long")
        # leading 0x00 is the (unused) report number, stripped by the kernel
        n = os.write(self._fd, b"\x00" + payload.ljust(PACKET, b"\x00"))
        if n != PACKET + 1:
            raise StreamDockError(f"short write ({n})")

    @contextlib.contextmanager
    def _txn(self):
        """Serialise a packet sequence against other threads and processes."""
        with self._wlock:
            deadline = time.monotonic() + 5
            while True:  # never block forever on a stuck streamdockctl process
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline or self._closed.is_set():
                        raise StreamDockError("device is locked by another process")
                    time.sleep(0.01)
            try:
                yield
            finally:
                fcntl.flock(self._fd, fcntl.LOCK_UN)

    def _cmd(self, verb: bytes, args: bytes = b"") -> None:
        with self._txn():
            self._tx(_PREFIX + verb + args)

    # ---- commands --------------------------------------------------------
    def wake(self) -> None:
        self._cmd(b"DIS")

    def sleep(self) -> None:
        """Turn the screen off (wake() turns it back on)."""
        self._cmd(b"HAN")

    def set_brightness(self, percent: int) -> None:
        self._cmd(b"LIG", bytes([0, 0, max(0, min(100, int(percent)))]))

    def clear(self, slot: Optional[int] = None) -> None:
        kid = 0xFF if slot is None else slot_to_id(slot)
        self._cmd(b"CLE", bytes([0, 0, 0, kid]))

    def refresh(self) -> None:
        """Commit pending image/clear operations to the screen."""
        self._cmd(b"STP")

    def set_image_jpeg(self, slot: int, jpeg: bytes, refresh: bool = True) -> None:
        if not jpeg or len(jpeg) > JPEG_MAX:
            raise StreamDockError(f"bad JPEG size {len(jpeg)}")
        kid = slot_to_id(slot)
        with self._txn():  # header and chunks must not interleave with anything
            self._tx(_PREFIX + b"BAT" + len(jpeg).to_bytes(4, "big") + bytes([kid]))
            chunks = [jpeg[i:i + PACKET] for i in range(0, len(jpeg), PACKET)]
            for n, chunk in enumerate(chunks):
                try:
                    self._tx(chunk)
                except (OSError, StreamDockError):
                    # the device still expects the rest of the declared length;
                    # pad it out so the next command is not eaten as image data
                    for _ in chunks[n:]:
                        try:
                            self._tx(b"")
                        except (OSError, StreamDockError):
                            break
                    raise
            if refresh:
                self._tx(_PREFIX + b"STP")

    def set_image(self, slot: int, img, refresh: bool = True) -> None:
        size = KEY_SIZE if slot < KEY_COUNT else STRIP_SIZE
        self.set_image_jpeg(slot, encode_image(img, size), refresh)

    def firmware_version(self) -> Optional[str]:
        """Best-effort firmware string; None if the device does not answer."""
        for req, first in ((0xC201480A, 0), (0xC0144807, 1)):  # GINPUT(513), GFEATURE(20)
            buf = bytearray(513 if first == 0 else 20)
            buf[0] = first
            try:
                fcntl.ioctl(self._fd, req, buf)
            except OSError:
                continue
            for chunk in bytes(buf[1:]).split(b"\x00"):
                if len(chunk) >= 4 and all(32 <= c < 127 for c in chunk):
                    return chunk.decode()
        return None

    # ---- background threads ---------------------------------------------
    def _heartbeat_loop(self) -> None:
        if not self._heartbeat:
            return
        delay = 1.0
        while not self._closed.wait(delay):
            delay = self._heartbeat
            try:
                self._cmd(b"CONNECT")
            except StreamDockError:
                continue  # lock held by another process; try again next tick
            except OSError:
                return    # device gone; the reader thread reports it

    def _read_loop(self) -> None:
        while not self._closed.is_set():
            try:
                r, _, _ = select.select([self._fd, self._wake_r], [], [])
                if self._closed.is_set():
                    return
                data = os.read(self._fd, PACKET)
            except OSError:
                data = b""
            if not data:
                if not self._closed.is_set() and self.on_disconnect:
                    self.on_disconnect()
                return
            if self.raw_hook:
                self.raw_hook(data)
            self._handle(data)

    def _handle(self, d: bytes) -> None:
        if len(d) < 11 or d[0:3] != b"ACK" or d[5:7] != b"OK":
            return
        kid, state = d[9], d[10]
        slot = id_to_slot(kid)
        if slot is None or slot >= KEY_COUNT:
            return  # 0x00 = none, 0xFF = write ack, strip never reports
        if state == 1:
            if slot not in self._held:
                self._held.add(slot)
                self._emit(slot, True)
        else:
            if slot in self._held:
                self._held.discard(slot)
            else:
                self._emit(slot, True)  # firmware that only reports clicks
            self._emit(slot, False)

    def _emit(self, slot: int, pressed: bool) -> None:
        cb = self.on_key
        if cb:
            try:
                cb(slot, pressed)
            except Exception:  # a broken callback must not kill the reader
                import traceback
                traceback.print_exc()
