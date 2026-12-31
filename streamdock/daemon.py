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

from .config import BANNERS, DEFAULT_CONFIG, WIDE, clip_label, ensure_config, load_config
from .device import (KEY_COUNT, KEY_SIZE, SLOT_COUNT, STRIP_COUNT, STRIP_SIZE, StreamDock,
                     StreamDockError, encode_image, find_devices)
from . import apps, icons, idle, players, render, stats, status
from .render import Banner, render_song, render_tile

SONG_EVERY = 2.0      # seconds between looks at what is playing, on pages that show it
FRAME = 0.1           # seconds between pictures of a scrolling banner
ART_RETRY = 15.0      # seconds until a cover that could not be downloaded is tried again
STATUS_EVERY = 5.0    # seconds between looks whether the status file is still in place
SHIFT_TIMEOUT = 5.0   # seconds an armed shift key waits for the next key
IDLE_RETRY = 30.0     # seconds until the idle watcher is started again after it gave up
IDLE_STALE = 10.0     # seconds without word from the idle watcher after which it is not believed
_SESSION_VARS = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS",
                 "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


@functools.lru_cache(maxsize=512)
def _tile_jpeg(size, label, icon, icon_mtime, bg, fg, font, font_size, wrap=False) -> bytes:
    return encode_image(render_tile(size, label=label, icon=icon, bg=bg, fg=fg,
                                    font=font, font_size=font_size, wrap=wrap), size)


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
        self.pending: tuple[str, int, float] | None = None  # (page, slot, deadline) of a tap
        #                                     that may still become a double tap
        self.shift_until = 0.0              # monotonic deadline while shift is armed
        self.song: dict | None = None       # what is playing, see poll_song()
        self.song_key = None
        self.song_due, self.song_busy = 0.0, False
        self.art_retry = 0.0                # when to try for the cover again, 0: no need
        self.song_tiles: dict = {}          # JPEGs drawn for that song
        self.banner: Banner | None = None   # a new song announced across a row of tiles
        self.banner_at = self.banner_next = 0.0
        self.banner_tiles: dict[int, bytes] = {}    # slot -> what it shows of the banner
        self.banner_song = None             # announced last, so a pause does not repeat it
        self.last_player = ""               # bus name of the player last controlled
        self.status_path = ""               # where to report to the editor, set by run()
        self.wanted: tuple | None = None    # (state, extra) to report
        self.reported: tuple | None = None  # what was written last
        self.status_due, self.status_error = 0.0, ""
        self.dimmed = False                 # brightness is down because nobody is there
        self.idle_since: float | None = None    # monotonic time of the last input the desktop saw
        self.idle_heard = 0.0               # when the idle watcher last said so
        self.touched = time.monotonic()     # when a key of the dock was last pressed
        self.watcher: subprocess.Popen | None = None    # python -m streamdock.idle
        self.watcher_due, self.watcher_error = 0.0, ""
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
        self.song_tiles.clear()
        self.apps = None                   # look again for newly installed applications
        for cache in (_tile_jpeg, render._font, render._font_path, render.font_for, icons.glyph_image,
                      icons._family_file, icons._file_for, icons._preferred):
            cache.cache_clear()  # pick up fonts installed since the last load
        log(f"config loaded: {len(cfg['pages'])} page(s), showing '{self.page}'")
        return True

    def slot_cfg(self, page: str, slot: int) -> dict:
        p = self.cfg["pages"].get(page, {})
        if slot < KEY_COUNT:
            return p.get("keys", {}).get(str(slot), {})
        return p.get("strip", {}).get(str(slot - KEY_COUNT), {})

    def song_view(self, slot: int) -> tuple[str, int, int] | None:
        """(what to show, slot it is set on, which tile of it) while music plays."""
        first = self.slot_cfg(self.page, KEY_COUNT).get("playing")
        if slot >= KEY_COUNT and first in WIDE:
            return first, KEY_COUNT, slot - KEY_COUNT
        kind = self.slot_cfg(self.page, slot).get("playing")
        return (kind, slot, 0) if kind else None

    def app(self, app_id: str) -> dict | None:
        return self.installed().get(app_id)

    def installed(self) -> dict:
        found = self.apps               # a reload may reset self.apps while we work
        if found is None:
            try:
                os.environ.setdefault("XDG_CURRENT_DESKTOP",
                                      self._env().get("XDG_CURRENT_DESKTOP", ""))
                found = {a["id"]: a for a in apps.list_apps()}
            except Exception as e:
                log(f"cannot list applications: {e}")
                found = {}
            self.apps = found
        return found

    # ---- drawing ---------------------------------------------------------
    def tile(self, slot: int) -> bytes:
        if slot in self.banner_tiles:
            return self.banner_tiles[slot]
        if self.song and (view := self.song_view(slot)):
            try:
                return self.song_tile(*view)
            except Exception as e:      # then the normal look will do
                log(f"cannot draw the song on slot {slot}: {e}")
        c = self.slot_cfg(self.page, slot)
        d = self.cfg["settings"]
        icon, label = apps.decorate(c, self.app)
        if "live" in c:
            label = self.live_text.get((self.page, slot), label)
        size = KEY_SIZE if slot < KEY_COUNT else STRIP_SIZE
        bg, fg = c.get("bg", d.get("bg", "#000000")), c.get("fg", d.get("fg", "#ffffff"))
        if c.get("shift") and self.shift_until:
            bg, fg = fg, bg                 # an armed shift key is shown inverted
        failures = icons.fc_failures
        try:
            jpeg = _tile_jpeg(
                size, label, icon, _mtime(icon), bg, fg, c.get("font", d.get("font", "")),
                c.get("font_size", 0), stats.is_song(c.get("live")))
            if icons.fc_failures != failures:   # fontconfig hiccup: do not keep that tile
                _tile_jpeg.cache_clear()
            return jpeg
        except Exception as e:  # a bad tile must never take the daemon down
            log(f"cannot render slot {slot} on page '{self.page}': {e}")
            return _tile_jpeg(size, "!", "", 0.0, "#400000", "#ffffff", "", 0)

    def song_tile(self, kind: str, slot: int, part: int) -> bytes:
        c, d = self.slot_cfg(self.page, slot), self.cfg["settings"]
        size = KEY_SIZE if slot < KEY_COUNT else STRIP_SIZE
        look = {"bg": c.get("bg", d.get("bg", "#000000")), "fg": c.get("fg", d.get("fg", "#ffffff")),
                "font": c.get("font", d.get("font", ""))}
        key = (kind, size, *look.values())
        if key not in self.song_tiles:
            self.song_tiles[key] = [encode_image(t, size) for t in render_song(
                kind, self.song, size, STRIP_COUNT, **look)]
        return self.song_tiles[key][part]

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
        self.dock.set_brightness(self.shown_brightness())
        self.draw_page(force=True)

    # ---- dimming while nobody is at the computer --------------------------
    def dim_after(self) -> float:
        """Seconds without input until the dock dims, 0: never."""
        return self.cfg["settings"].get("dim_after", 0) * 60

    def shown_brightness(self) -> int:
        if not self.dimmed:
            return self.brightness
        return min(self.brightness, self.cfg["settings"].get("dim_brightness", 10))

    def update_dim(self) -> None:
        """Dim or light up, by how long mouse, keyboard and the dock's keys were left alone."""
        now, after = time.monotonic(), self.dim_after()
        known = self.idle_since is not None and now - self.idle_heard <= IDLE_STALE
        dim = bool(after and known and now - max(self.idle_since, self.touched) >= after)
        if dim == self.dimmed:
            return
        self.dimmed = dim
        if dim:
            log(f"nobody there for {self.cfg['settings']['dim_after']:g} min: "
                f"brightness {self.shown_brightness()}%")
        else:
            log(f"brightness back to {self.brightness}%")
        if self.dock:
            self.dock.set_brightness(self.shown_brightness())

    def watch_idle(self) -> None:
        """Keep the idle watcher running while dimming is wanted, and only then."""
        if not self.dim_after():
            self.stop_watcher()
            self.watcher_due, self.watcher_error = 0.0, ""
            return
        if self.watcher or time.monotonic() < self.watcher_due:
            return
        self.watcher_due = time.monotonic() + IDLE_RETRY
        env = self._env()
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (
            os.path.dirname(os.path.dirname(os.path.abspath(idle.__file__))),
            env.get("PYTHONPATH"))))
        try:
            proc = subprocess.Popen([sys.executable, "-P", "-m", "streamdock.idle"], env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, errors="replace")
        except (OSError, ValueError) as e:
            self._watcher_failed(str(e))
            return
        self.watcher = proc
        threading.Thread(target=self._read_idle, args=(proc,), daemon=True).start()

    def _read_idle(self, proc) -> None:
        error = ""
        try:
            for line in proc.stdout:
                line = line.strip()
                if line.isdigit():
                    self.events.put(("idle", proc, time.monotonic() - int(line) / 1000))
                elif line.startswith("error:"):
                    error = line[6:].strip()
        except (OSError, ValueError):
            pass
        finally:
            proc.wait()
            self.events.put(("idle-end", proc, error or f"it stopped ({proc.returncode})"))

    def stop_watcher(self) -> None:
        proc, self.watcher = self.watcher, None
        self.idle_since = None
        if proc:
            try:
                proc.terminate()
            except OSError:
                pass

    def _watcher_failed(self, why: str) -> None:
        if why != self.watcher_error:       # say it once, not at every try
            log(f"cannot tell whether somebody is at the computer, so the dock stays bright: {why}")
            self.watcher_error = why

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

    def _media(self, slot, value: str) -> None:
        """Send play/pause, next, ... to a media player, chosen when the job runs."""
        action, target = players.split(value)
        ignore = self.cfg["settings"].get("ignore_messengers", True)

        def job():
            env = self._env()
            try:
                found = players.list_players(env)
                p = players.choose(found, action, target, self.last_player, ignore,
                                   self.installed().values() if target else ())
                if p:
                    log(f"key {slot}: {action} -> {p['name']}")
                    players.send(p, action, env)
                    self.last_player = p["bus"]
                    return
            except players.PlayerError as e:
                log(f"key {slot}: {action} failed: {e}")
                return
            if target:
                log(f"key {slot}: {target} is not running")
            elif found:     # the media key could end up at a player we just ruled out
                log(f"key {slot}: no running player can do {action}")
            else:           # maybe a player that only knows the media keys
                log(f"key {slot}: no player found, sending the media key")
                self._xdotool("key", "--clearmodifiers", players.ACTIONS[action][1])
        self.jobs.put(job)

    def _xdotool(self, *args: str, timeout: float = 5.0) -> None:
        def job():
            if not shutil.which("xdotool"):
                log("xdotool is not installed; cannot send keys")
                return
            try:
                subprocess.run(["xdotool", *args], timeout=timeout, env=self._env())
            except subprocess.TimeoutExpired:   # its message would put the typed text in the log
                log(f"xdotool {args[0]} timed out")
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

    # ---- key presses: tap, double tap, shift + tap ------------------------
    def press(self, slot: int, at: float | None = None) -> None:
        """One key press from the dock (it reports clicks only, never how long).

        at is when the dock reported it (time.monotonic()), so a busy moment
        in the main loop cannot turn a double tap into two taps.
        """
        now = time.monotonic() if at is None else at
        if self.pending:
            p_page, p_slot, deadline = self.pending
            self.pending = None
            if (p_page, p_slot) == (self.page, slot) and now <= deadline:
                self.run_actions(slot, "double")
                return
            if p_page == self.page:
                page = self.page
                self.run_actions(p_slot)     # another key came first: that was a single tap
                if self.page != page:
                    # the tap switched page while its old page was still on screen,
                    # so this press was meant for a key that is no longer there
                    log(f"key {slot}: ignored, page changed to '{self.page}' just before")
                    return
        c = self.slot_cfg(self.page, slot)
        if c.get("shift"):
            self.set_shift(not self.shift_until)
            return
        if self.shift_until:
            self.set_shift(False)
            self.run_actions(slot, "shifted" if "shifted" in c else None)
            return
        if "double" in c:
            ms = self.cfg["settings"].get("double_tap_ms", 300)
            self.pending = (self.page, slot, now + ms / 1000)
            return
        self.run_actions(slot)

    def set_shift(self, on: bool) -> None:
        self.shift_until = time.monotonic() + SHIFT_TIMEOUT if on else 0.0
        if self.dock:
            self.draw_page()

    def next_timer(self) -> float:
        """Seconds until a waiting single tap or the shift timeout is due (at most 0.5)."""
        due = [t for t in (self.pending and self.pending[2], self.shift_until,
                             self.banner and self.banner_next) if t]
        return max(0.0, min(min(due) - time.monotonic(), 0.5)) if due else 0.5

    def run_timers(self) -> None:
        """Run a single tap whose double-tap window has passed; cancel a stale shift."""
        now = time.monotonic()
        if self.banner and self.dock and now >= self.banner_next and self.events.empty():
            self.banner_frame()
        # wait while events are queued: one may be the second tap, stamped in time
        if self.pending and now > self.pending[2] and self.events.empty():
            p_page, p_slot, _ = self.pending
            self.pending = None
            if p_page == self.page:
                self.run_actions(p_slot)
        if self.shift_until and now >= self.shift_until:
            log("shift cancelled (no key pressed)")
            self.set_shift(False)

    def run_actions(self, slot: int, gesture: str | None = None) -> None:
        c = self.slot_cfg(self.page, slot)
        if gesture:
            c = c.get(gesture, {})
            slot = f"{slot} ({'double tap' if gesture == 'double' else 'shift'})"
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
        if "media" in c:
            self._media(slot, c["media"])
        if "text" in c:
            self._xdotool("type", "--clearmodifiers", "--delay", "4", "--", c["text"],
                          timeout=10 + len(c["text"]) * 0.05)
        if "brightness" in c and self.dock:
            v = c["brightness"]
            n = self.brightness + int(v) if v[0] in "+-" else int(v)
            self.brightness = max(0, min(100, n))
            self.dock.set_brightness(self.shown_brightness())
        if "page" in c:
            self.switch_page(c["page"])

    def switch_page(self, name: str) -> None:
        if name not in self.cfg["pages"]:
            log(f"unknown page '{name}'")
            return
        self.page = name
        self.stop_banner()
        self.live_due.clear()
        self.pending = None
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
        out, limits = "?", (12, 120) if stats.is_song(cmd) else ()
        try:
            if stats.is_stat(cmd):      # built-in value, no shell involved
                out = clip_label(stats.read(cmd, title, max_age=every * 1.5 + 2), *limits)
                return
            out = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                 errors="replace", timeout=10, env=self._env(),
                                 stdin=subprocess.DEVNULL).stdout[:4096]
            out = clip_label(out.strip(), *limits)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            self.events.put(("live", key, out))

    # ---- the song playing, for slots with `playing` set -------------------
    def poll_song(self) -> None:
        now = time.monotonic()
        if not (self.cfg["settings"].get("song_banner")
                or any(self.song_view(s) for s in range(SLOT_COUNT))):
            self.song, self.song_key, self.song_due = None, None, 0.0
            return
        if self.song_busy or now < self.song_due:
            return
        self.song_due, self.song_busy = now + SONG_EVERY, True
        known = self.song_key
        if self.art_retry and now >= self.art_retry:
            known, self.art_retry = None, now + ART_RETRY
        threading.Thread(target=self._run_song, args=(known,), daemon=True).start()

    def _run_song(self, known) -> None:
        """Queue ("song", key, song) when it changed; an empty dict when nothing plays."""
        key, song = known, None
        try:
            found = players.now_playing(paused=False)
            key = found and (*found.values(), players.art_stamp(found["art_url"]))
            if key != known:
                song = {**found, "art": players.load_art(found["art_url"])} if found else {}
        except players.PlayerError:
            pass
        except Exception as e:
            log(f"cannot read the song playing: {e}")
        finally:
            self.events.put(("song", key, song))

    # ---- banner: a new song across a row, once ---------------------------
    def start_banner(self) -> None:
        d, name = self.cfg["settings"], (self.song["artist"], self.song["title"])
        if d.get("song_banner") not in BANNERS or name == self.banner_song or not self.dock:
            return
        self.banner_song = name
        row = BANNERS.index(d["song_banner"])
        slots = [row * 5 + i for i in range(5)]
        slots.insert(0 if d.get("strip_side") == "left" else 5, KEY_COUNT + row)
        try:
            self.banner = Banner(self.song, [KEY_SIZE if s < KEY_COUNT else STRIP_SIZE for s in slots],
                                 d.get("bg", "#000000"), d.get("fg", "#ffffff"), d.get("font", ""))
        except (ValueError, OSError) as e:      # a colour or font that cannot be used
            log(f"cannot draw the song banner: {e}")
            self.stop_banner()
            return
        self.banner_at = time.monotonic()
        self.banner_tiles = dict.fromkeys(slots, b"")
        self.banner_frame()                     # device errors go to the main loop

    def stop_banner(self) -> None:
        self.banner, self.banner_tiles = None, {}

    def banner_frame(self) -> None:
        now = time.monotonic()
        t = now - self.banner_at
        if t >= self.banner.seconds:
            self.stop_banner()
            self.draw_page()            # the buttons come back
            return
        for slot, img in zip(self.banner_tiles, self.banner.frame(t)):
            # small pictures: the dock can miss a press while it receives one
            self.banner_tiles[slot] = encode_image(img, img.width, target=3000)
        self.draw_page()
        hold = self.banner.HOLD
        if self.banner.moving(t):
            self.banner_next = time.monotonic() + FRAME
        elif t <= hold and self.banner.scroll:
            self.banner_next = self.banner_at + hold + 0.01
        else:
            self.banner_next = self.banner_at + self.banner.seconds

    # ---- device ----------------------------------------------------------
    def report(self, state: str, **extra) -> None:
        """Tell the editor how the dock is doing."""
        self.wanted = (state, extra)
        self.flush_status()

    def flush_status(self) -> None:
        """Write the status if it changed, could not be written before, or the file is gone.

        A second daemon started by hand takes the file over and removes it when it ends.
        """
        self.status_due = time.monotonic() + STATUS_EVERY
        if not self.status_path or not self.wanted:
            return
        if self.reported == self.wanted and status.read(self.status_path):
            return
        try:
            status.write(self.status_path, self.wanted[0], **self.wanted[1])
            self.reported, self.status_error = self.wanted, ""
        except OSError as e:
            if str(e) != self.status_error:     # say it once, not on every try
                log(f"cannot write {self.status_path}: {e}")
                self.status_error = str(e)

    def connect(self) -> bool:
        if not find_devices():
            self.report("waiting")
            return False
        dock = None
        try:
            dock = StreamDock()
            dock.on_key = lambda slot, pressed: self.events.put(
                ("key", slot, time.monotonic() if pressed else None))
            dock.on_disconnect = lambda d=dock: self.events.put(("gone", d, None))
            dock.start(brightness=self.shown_brightness())
            self.dock = dock
            self.sent.clear()
            self.draw_page(force=True)
            self.connect_error = ""
            firmware = dock.firmware_version()
            log(f"connected {dock.path}, firmware {firmware}")
            self.report("connected", firmware=firmware)
            return True
        except (OSError, StreamDockError) as e:
            if str(e) != self.connect_error:     # say it once, not every two seconds
                log(f"cannot open device: {e}")
                self.connect_error = str(e)
            self.report("error", error=str(e))
            self.dock = None
            if dock:
                dock.close(blank=False)
            return False

    def drop(self) -> None:
        dock, self.dock = self.dock, None
        self.stop_banner()
        self.pending, self.shift_until = None, 0.0
        if dock:
            dock.close(blank=False)
            log("device disconnected, waiting for it to come back")
            self.report("waiting")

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
        self.status_path = status.status_path()
        self.report("starting")
        try:
            self._loop()
        finally:
            if self.status_path:
                status.remove(self.status_path)

    def _loop(self) -> None:
        self._probe_scopes()
        threading.Thread(target=self._job_loop, daemon=True).start()
        retry_at = 0.0
        while not self.stop:
            if time.monotonic() >= self.status_due:
                self.flush_status()
            try:
                if self.dock is None and time.monotonic() >= retry_at:
                    retry_at = time.monotonic() + 2
                    self.connect()
                self.step()
            except (OSError, StreamDockError) as e:
                log(f"I/O error: {e}")
                self.drop()
                retry_at = time.monotonic() + 1
        self.stop_watcher()
        if self.dock:
            self.dock.close(blank=True)

    def step(self) -> None:
        self.watch_idle()
        self.update_dim()
        if self.dock:
            self.poll_live()
            self.poll_song()
            offset = time.time() - time.monotonic()
            if abs(offset - self.clock_offset) > 5:  # woke from suspend (or clock set)
                log("clock jump detected, reinitialising the panel")
                self.reinit()
            self.clock_offset = offset
        if _mtime(self.config_path) != self.cfg_mtime:
            self.events.put(("reload", None, None))
            self.cfg_mtime = _mtime(self.config_path)
        try:
            # presses already queued are handled before any timer, see press()
            kind, a, b = self.events.get(timeout=self.next_timer())
        except queue.Empty:
            self.run_timers()
            return
        try:
            self.handle(kind, a, b)
        finally:
            self.run_timers()

    def handle(self, kind, a, b) -> None:
        if kind == "quit":
            self.stop = True
        elif kind == "gone":
            if a is self.dock:
                self.drop()
        elif kind == "reload":
            if self.load_config() and self.dock:
                self.pending, self.shift_until = None, 0.0
                self.stop_banner()
                self.reinit()
        elif kind == "key":
            if b and self.dock:          # b: when it was pressed, None for a release
                self.touched = time.monotonic()
                self.update_dim()           # a dimmed dock lights up, and the key works as usual
                covered = bool(self.banner)
                self.stop_banner()          # the press works as usual, and ends the banner
                self.press(a, b)
                if covered and self.dock:
                    self.draw_page()
        elif kind == "idle":
            if a is self.watcher:
                self.idle_since, self.idle_heard = b, time.monotonic()
                self.watcher_error = ""
                self.update_dim()
        elif kind == "idle-end":
            if a is self.watcher:
                self.watcher = None
                self.idle_since = None
                self._watcher_failed(b)
                self.update_dim()
        elif kind == "live":
            self.live_busy.discard(a)
            if self.live_text.get(a) != b:
                self.live_text[a] = b
                if self.dock and a[0] == self.page and self.draw_slot(a[1]):
                    self.dock.refresh()
        elif kind == "song":
            self.song_busy = False
            if b is None:                # could not look, or nothing new
                return
            missing = bool(b) and not b["art"] and b.get("art_url", "").startswith("https:")
            if missing and a == self.song_key:      # still no cover: leave the tiles alone
                return
            self.song_key, self.song = a, b or None
            self.art_retry = time.monotonic() + ART_RETRY if missing else 0.0
            self.song_tiles.clear()
            if self.dock:
                self.draw_page()
            if self.song:
                self.start_banner()
