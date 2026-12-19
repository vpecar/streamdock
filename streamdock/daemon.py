"""Config-driven daemon: pages of keys with labels/icons and actions."""
from __future__ import annotations

import functools
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time

from .config import DEFAULT_CONFIG, clip_label, ensure_config, load_config
from .device import (KEY_COUNT, KEY_SIZE, SLOT_COUNT, STRIP_SIZE, StreamDock,
                     StreamDockError, encode_image, find_devices)
from . import apps, icons, render, stats
from .render import render_tile

_SESSION_VARS = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS",
                 "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


@functools.lru_cache(maxsize=512)
def _tile_jpeg(size, label, icon, icon_mtime, bg, fg, font, font_size) -> bytes:
    return encode_image(render_tile(size, label=label, icon=icon, bg=bg, fg=fg,
                                    font=font, font_size=font_size), size)


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(os.path.expanduser(path)) if path else 0.0
    except (OSError, ValueError):
        return 0.0


class Daemon:
    def __init__(self, config_path: str = DEFAULT_CONFIG):
        self.config_path = config_path
        self.cfg: dict = {"settings": {}, "pages": {}}
        self.cfg_mtime = 0.0
        self.page = ""
        self.brightness = 60
        self.dock: StreamDock | None = None
        # SimpleQueue.put is reentrant, so it is safe to call from signal handlers
        self.events: queue.SimpleQueue = queue.SimpleQueue()
        self.jobs: queue.SimpleQueue = queue.SimpleQueue()  # slow actions (xdotool)
        self.sent: dict[int, bytes] = {}        # slot -> last JPEG on screen
        self.live_text: dict[tuple[str, int], str] = {}
        self.live_due: dict[tuple[str, int], float] = {}
        self.live_busy: set[tuple[str, int]] = set()
        self.clock_offset = time.time() - time.monotonic()
        self.session_env: dict = {}
        self.session_env_at = 0.0
        self.use_scopes = False
        self.connect_error = ""
        self.apps: dict | None = None      # installed applications, scanned when needed
        self.stop = False

    # ---- config ----------------------------------------------------------
    def load_config(self) -> bool:
        self.cfg_mtime = _mtime(self.config_path)
        try:
            cfg = load_config(self.config_path, missing_ok=False)
        except Exception as e:  # whatever is in the file, keep running
            log(f"config error ({self.config_path}): {e} - keeping previous config")
            return False
        self.cfg = cfg
        self.brightness = cfg["settings"].get("brightness", 60)
        if self.page not in cfg["pages"]:
            self.page = cfg["settings"]["default_page"]
        self.live_due.clear()
        self.apps = None                   # look again for newly installed applications
        for cache in (_tile_jpeg, render._font, render._font_path, icons.glyph_image,
                      icons._family_file, icons._file_for, icons._preferred):
            cache.cache_clear()  # pick up fonts installed since the last load
        log(f"config loaded: {len(cfg['pages'])} page(s), showing '{self.page}'")
        return True

    def slot_cfg(self, page: str, slot: int) -> dict:
        p = self.cfg["pages"].get(page, {})
        if slot < KEY_COUNT:
            return p.get("keys", {}).get(str(slot), {})
        return p.get("strip", {}).get(str(slot - KEY_COUNT), {})

    def app(self, app_id: str) -> dict | None:
        if self.apps is None:
            try:
                os.environ.setdefault("XDG_CURRENT_DESKTOP",
                                      self._env().get("XDG_CURRENT_DESKTOP", ""))
                self.apps = {a["id"]: a for a in apps.list_apps()}
            except Exception as e:
                log(f"cannot list applications: {e}")
                self.apps = {}
        return self.apps.get(app_id)

    # ---- drawing ---------------------------------------------------------
    def tile(self, slot: int) -> bytes:
        c = self.slot_cfg(self.page, slot)
        d = self.cfg["settings"]
        icon, label = apps.decorate(c, self.app)
        if "live" in c:
            label = self.live_text.get((self.page, slot), label)
        size = KEY_SIZE if slot < KEY_COUNT else STRIP_SIZE
        failures = icons.fc_failures
        try:
            jpeg = _tile_jpeg(
                size, label, icon, _mtime(icon), c.get("bg", d.get("bg", "#000000")),
                c.get("fg", d.get("fg", "#ffffff")), c.get("font", d.get("font", "")),
                c.get("font_size", 0))
            if icons.fc_failures != failures:   # fontconfig hiccup: do not keep that tile
                _tile_jpeg.cache_clear()
            return jpeg
        except Exception as e:  # a bad tile must never take the daemon down
            log(f"cannot render slot {slot} on page '{self.page}': {e}")
            return _tile_jpeg(size, "!", "", 0.0, "#400000", "#ffffff", "", 0)

    def draw_slot(self, slot: int, force: bool = False) -> bool:
        jpeg = self.tile(slot)
        if not force and self.sent.get(slot) == jpeg:
            return False
        self.dock.set_image_jpeg(slot, jpeg, refresh=False)
        self.sent[slot] = jpeg
        return True

    def draw_page(self, force: bool = False) -> None:
        changed = [self.draw_slot(s, force) for s in range(SLOT_COUNT)]
        if any(changed):
            self.dock.refresh()

    def reinit(self) -> None:
        """Bring the panel back to a known state and repaint everything."""
        self.dock.wake()
        self.dock.set_brightness(self.brightness)
        self.draw_page(force=True)

    # ---- actions ---------------------------------------------------------
    def _env(self) -> dict:
        """Environment for child processes, with the desktop session's variables.

        Started at login from systemd the daemon can come up before the session
        exports DISPLAY, so ask the user manager for them when they are missing.
        """
        env = dict(os.environ)
        if "DISPLAY" in env:
            return env
        if time.monotonic() - self.session_env_at > 10 or not self.session_env_at:
            found = {}
            try:
                out = subprocess.run(["systemctl", "--user", "show-environment"],
                                     capture_output=True, text=True, timeout=3).stdout
                for line in out.splitlines():
                    k, sep, v = line.partition("=")
                    if sep and k in _SESSION_VARS and not v.startswith("$'"):
                        found[k] = v
            except (OSError, subprocess.SubprocessError):
                pass
            self.session_env, self.session_env_at = found, time.monotonic()
        env.update(self.session_env)
        return env

    def _spawn(self, cmd: str) -> None:
        argv = ["sh", "-c", cmd]
        if self.use_scopes:
            # own scope, so restarting the service does not kill what it launched
            argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--"] + argv
        try:
            subprocess.Popen(argv, start_new_session=True, env=self._env(),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except (OSError, ValueError) as e:
            log(f"cannot run {cmd!r}: {e}")

    def _probe_scopes(self) -> None:
        """Under systemd, launch commands in their own scope if that works here."""
        if not os.environ.get("INVOCATION_ID") or not shutil.which("systemd-run"):
            return
        try:
            self.use_scopes = subprocess.run(
                ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--", "true"],
                capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.SubprocessError):
            pass
        if not self.use_scopes:
            log("systemd-run scopes unavailable; launched programs will stop with the service")

    def _xdotool(self, *args: str, timeout: float = 5.0) -> None:
        def job():
            if not shutil.which("xdotool"):
                log("xdotool is not installed; cannot send keys")
                return
            try:
                subprocess.run(["xdotool", *args], timeout=timeout, env=self._env())
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                log(f"xdotool failed: {e}")
        self.jobs.put(job)

    def _job_loop(self) -> None:
        while True:
            job = self.jobs.get()
            try:
                job()
            except Exception as e:
                log(f"action failed: {e}")

    def run_actions(self, slot: int) -> None:
        c = self.slot_cfg(self.page, slot)
        if "app" in c:
            app = self.app(c["app"])
            if app:
                log(f"key {slot}: open {app['name']}")
                self._spawn(app["command"])
            else:
                log(f"key {slot}: application {c['app']!r} is not installed")
        if "command" in c:
            cmds = c["command"] if isinstance(c["command"], list) else [c["command"]]
            for cmd in cmds:
                log(f"key {slot}: run {cmd!r}")
                self._spawn(cmd)
        if "keys" in c:
            self._xdotool("key", "--clearmodifiers", *c["keys"].split())
        if "text" in c:
            self._xdotool("type", "--clearmodifiers", "--delay", "4", "--", c["text"],
                          timeout=10 + len(c["text"]) * 0.05)
        if "brightness" in c and self.dock:
            v = c["brightness"]
            n = self.brightness + int(v) if v[0] in "+-" else int(v)
            self.brightness = max(0, min(100, n))
            self.dock.set_brightness(self.brightness)
        if "page" in c:
            self.switch_page(c["page"])

    def switch_page(self, name: str) -> None:
        if name not in self.cfg["pages"]:
            log(f"unknown page '{name}'")
            return
        self.page = name
        self.live_due.clear()
        if self.dock:
            self.draw_page()

    # ---- live labels -----------------------------------------------------
    def poll_live(self) -> None:
        now = time.monotonic()
        for slot in range(SLOT_COUNT):
            c = self.slot_cfg(self.page, slot)
            key = (self.page, slot)
            if "live" not in c or key in self.live_busy or self.live_due.get(key, 0) > now:
                continue
            every = max(1.0, float(c.get("interval", 10)))
            self.live_due[key] = now + every
            self.live_busy.add(key)
            threading.Thread(target=self._run_live,
                             args=(key, c["live"], c.get("label", ""), every),
                             daemon=True).start()

    def _run_live(self, key, cmd: str, title: str = "", every: float = 10.0) -> None:
        out = "?"
        try:
            if stats.is_stat(cmd):      # built-in value, no shell involved
                out = clip_label(stats.read(cmd, title, max_age=every * 1.5 + 2))
                return
            out = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                 errors="replace", timeout=10, env=self._env(),
                                 stdin=subprocess.DEVNULL).stdout[:4096]
            out = clip_label(out.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            self.events.put(("live", key, out))

    # ---- device ----------------------------------------------------------
    def connect(self) -> bool:
        if not find_devices():
            return False
        dock = None
        try:
            dock = StreamDock()
            dock.on_key = lambda slot, pressed: self.events.put(("key", slot, pressed))
            dock.on_disconnect = lambda d=dock: self.events.put(("gone", d, None))
            dock.start(brightness=self.brightness)
            self.dock = dock
            self.sent.clear()
            self.draw_page(force=True)
            self.connect_error = ""
            log(f"connected {dock.path}, firmware {dock.firmware_version()}")
            return True
        except (OSError, StreamDockError) as e:
            if str(e) != self.connect_error:     # say it once, not every two seconds
                log(f"cannot open device: {e}")
                self.connect_error = str(e)
            self.dock = None
            if dock:
                dock.close(blank=False)
            return False

    def drop(self) -> None:
        dock, self.dock = self.dock, None
        if dock:
            dock.close(blank=False)
            log("device disconnected, waiting for it to come back")

    # ---- main loop -------------------------------------------------------
    def run(self) -> None:
        for sig, name in ((signal.SIGTERM, "quit"), (signal.SIGINT, "quit"),
                          (signal.SIGHUP, "reload")):
            signal.signal(sig, lambda *_, n=name: self.events.put((n, None, None)))
        try:
            if ensure_config(self.config_path):
                log(f"created a starter config at {self.config_path}")
        except OSError as e:
            log(f"cannot create {self.config_path}: {e}")
        if not self.load_config():
            raise SystemExit(1)
        self._probe_scopes()
        threading.Thread(target=self._job_loop, daemon=True).start()
        retry_at = 0.0
        while not self.stop:
            try:
                if self.dock is None and time.monotonic() >= retry_at:
                    retry_at = time.monotonic() + 2
                    self.connect()
                self.step()
            except (OSError, StreamDockError) as e:
                log(f"I/O error: {e}")
                self.drop()
                retry_at = time.monotonic() + 1
        if self.dock:
            self.dock.close(blank=True)

    def step(self) -> None:
        if self.dock:
            self.poll_live()
            offset = time.time() - time.monotonic()
            if abs(offset - self.clock_offset) > 5:  # woke from suspend (or clock set)
                log("clock jump detected, reinitialising the panel")
                self.reinit()
            self.clock_offset = offset
        if _mtime(self.config_path) != self.cfg_mtime:
            self.events.put(("reload", None, None))
            self.cfg_mtime = _mtime(self.config_path)
        try:
            kind, a, b = self.events.get(timeout=0.5)
        except queue.Empty:
            return
        if kind == "quit":
            self.stop = True
        elif kind == "gone":
            if a is self.dock:
                self.drop()
        elif kind == "reload":
            if self.load_config() and self.dock:
                self.reinit()
        elif kind == "key":
            if b and self.dock:
                self.run_actions(a)
        elif kind == "live":
            self.live_busy.discard(a)
            if self.live_text.get(a) != b:
                self.live_text[a] = b
                if self.dock and a[0] == self.page and self.draw_slot(a[1]):
                    self.dock.refresh()
