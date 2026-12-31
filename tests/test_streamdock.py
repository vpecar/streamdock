"""Tests that need no hardware. Run: python3 -m unittest discover -s tests"""
import io
import json
import os
import socket
import struct
import tarfile
import tempfile
import threading
import time
import tomllib
import unittest
from unittest import mock
import urllib.error
import urllib.request

from PIL import Image

from streamdock import (apps, backup, config, daemon, device, gui, icons, idle, players, render,
                        stats, status)
from streamdock.render import Banner, render_song, render_tile, wrap_tiles


class DeviceIO(unittest.TestCase):
    """StreamDock against a plain file standing in for the hidraw node."""

    def make(self):
        self.tmp = tempfile.NamedTemporaryFile()
        self.addCleanup(self.tmp.close)
        dock = device.StreamDock(self.tmp.name, heartbeat=0)
        self.addCleanup(lambda: dock.close(blank=False))
        return dock

    def packets(self):
        with open(self.tmp.name, "rb") as f:
            data = f.read()
        self.assertEqual(len(data) % 513, 0)
        return [data[i + 1:i + 513] for i in range(0, len(data), 513)]

    def test_command_bytes(self):
        d = self.make()
        d.wake(); d.set_brightness(250); d.clear(); d.clear(0); d.refresh(); d.sleep()
        want = [b"CRT\0\0DIS", b"CRT\0\0LIG\0\0\x64", b"CRT\0\0CLE\0\0\0\xff",
                b"CRT\0\0CLE\0\0\0\x0d", b"CRT\0\0STP", b"CRT\0\0HAN"]
        self.assertEqual(self.packets(), [w.ljust(512, b"\0") for w in want])

    def test_image_transfer(self):
        d = self.make()
        jpeg = bytes(range(256)) * 5  # 1280 bytes -> 3 chunks
        d.set_image_jpeg(4, jpeg)
        p = self.packets()
        self.assertEqual(p[0][:13], b"CRT\0\0BAT" + (1280).to_bytes(4, "big") + b"\x01")
        self.assertEqual(b"".join(p[1:4])[:1280], jpeg)
        self.assertEqual(p[4][:8], b"CRT\0\0STP")
        self.assertEqual(len(p), 5)
        with self.assertRaises(device.StreamDockError):
            d.set_image_jpeg(0, b"x" * (device.JPEG_MAX + 1))

    def test_failed_chunk_is_padded(self):
        d = self.make()
        sent, real = [], d._tx
        def flaky(payload):
            if len(sent) == 2:           # header and first chunk went out
                sent.append(None)
                raise OSError("boom")
            sent.append(payload)
            real(payload)
        d._tx = flaky
        with self.assertRaises(OSError):
            d.set_image_jpeg(0, b"j" * 1500, refresh=False)
        # header + 3 chunks must still reach the device so it leaves image mode
        self.assertEqual(len(self.packets()), 4)

    def test_passive_start_writes_nothing(self):
        d = self.make()
        gone = threading.Event()
        d.on_disconnect = gone.set
        d.start(passive=True)
        self.assertTrue(gone.wait(2))    # a plain file reads as EOF
        self.assertEqual(self.packets(), [])

    def test_lock_timeout(self):
        import fcntl
        d = self.make()
        other = os.open(self.tmp.name, os.O_RDWR)
        self.addCleanup(os.close, other)
        fcntl.flock(other, fcntl.LOCK_EX)
        d._closed.set()                  # makes the wait give up at once
        with self.assertRaises(device.StreamDockError):
            d.wake()
        d._closed.clear()
        fcntl.flock(other, fcntl.LOCK_UN)
        d.wake()

    def test_key_state_machine(self):
        d = self.make()
        got = []
        d.on_key = lambda slot, down: got.append((slot, down))
        rep = lambda kid, state: b"ACK\0\0OK\0\0" + bytes([kid, state]) + bytes(501)
        d._handle(rep(0x0D, 1)); d._handle(rep(0x0D, 1)); d._handle(rep(0x0D, 0))
        self.assertEqual(got, [(0, True), (0, False)])
        got.clear()
        d._handle(rep(0x01, 0))                      # click-only firmware
        self.assertEqual(got, [(4, True), (4, False)])
        got.clear()
        for junk in (rep(0, 0), rep(0xFF, 0), rep(0x10, 1), b"NAK" + bytes(509), b"short"):
            d._handle(junk)
        self.assertEqual(got, [])


class Mapping(unittest.TestCase):
    def test_roundtrip(self):
        ids = [device.slot_to_id(s) for s in range(device.SLOT_COUNT)]
        self.assertEqual(sorted(ids), list(range(1, 19)))
        for s in range(device.SLOT_COUNT):
            self.assertEqual(device.id_to_slot(device.slot_to_id(s)), s)

    def test_corners(self):
        self.assertEqual(device.slot_to_id(0), 0x0D)   # top-left
        self.assertEqual(device.slot_to_id(4), 0x01)   # top-right
        self.assertEqual(device.slot_to_id(14), 0x03)  # bottom-right
        self.assertIsNone(device.id_to_slot(0))
        self.assertIsNone(device.id_to_slot(0xFF))
        with self.assertRaises(ValueError):
            device.slot_to_id(18)


class Encoding(unittest.TestCase):
    def test_jpeg(self):
        src = Image.effect_noise((300, 200), 80).convert("RGB")
        src.info["comment"] = b"x" * 5000
        data = device.encode_image(src)
        self.assertLessEqual(len(data), device.JPEG_MAX)
        self.assertNotIn(b"xxxxxxxx", data)
        out = Image.open(io.BytesIO(data))
        self.assertEqual(out.size, (85, 85))
        self.assertEqual(out.format, "JPEG")
        self.assertFalse(out.info.get("progressive"))

    def test_render_bad_inputs(self):
        for kw in ({"font": "/etc/passwd", "label": "x"}, {"icon": "/nonexistent.png"},
                   {"bg": "nope", "fg": "nope", "label": "a\nb"}, {"label": "W" * 500}):
            self.assertEqual(render_tile(85, **kw).size, (85, 85))


class Icons(unittest.TestCase):
    def test_every_builtin_draws(self):
        for name in icons.ICONS:
            mask = icons.glyph(name, 48)
            self.assertEqual(mask.size, (48, 48))
            self.assertIsNotNone(mask.getbbox(), name)

    def test_tiles_with_icons(self):
        for icon in ("builtin:play", "builtin:no-such-icon", "glyph:", "glyph:\U0010FFFF",
                     "glyph:A", "glyph:A@No Such Font Family"):
            for label in ("", "Text"):
                self.assertEqual(render_tile(85, icon=icon, label=label).size, (85, 85))

    def test_parse_glyph(self):
        self.assertEqual(icons.parse_glyph("glyph:X"), ("X", ""))
        self.assertEqual(icons.parse_glyph("glyph:X@Some Font"), ("X", "Some Font"))
        self.assertEqual(icons.parse_glyph("glyph:@"), ("@", ""))
        self.assertEqual(icons.parse_glyph("glyph:@@F"), ("@", "F"))
        self.assertEqual(icons.parse_glyph("glyph:" + "x" * 5000), ("x" * 8, ""))
        self.assertEqual(render_tile(85, icon="glyph:" + "\U0001F525" * 100000).size, (85, 85))
        self.assertEqual(icons._parse_charset("20-22 41 zz"), [0x20, 0x21, 0x22, 0x41])

    def test_font_lookup(self):
        if not icons.symbol_fonts() and not icons.font_chars("DejaVu Sans"):
            self.skipTest("fontconfig or fonts not available")
        self.assertEqual(icons._family_file("No Such Font Zzz")[0], "")
        self.assertEqual(icons._family_file("-a")[0], "")
        self.assertEqual(icons.font_chars("No Such Font Zzz"), [])
        for ch in "A1#":                     # ordinary text never comes from an emoji font
            self.assertNotIn("emoji", os.path.basename(icons._file_for(ord(ch))).lower())

    def test_glyph_is_drawn_in_text_colour(self):
        try:
            art = icons.glyph_image("glyph:A", 40, (255, 0, 0))
        except KeyError:
            self.skipTest("no usable font installed")
        solid = [p for p in art.getdata() if p[3] == 255]
        self.assertTrue(solid)
        self.assertTrue(all(p[0] >= 230 and p[1] <= 12 and p[2] <= 12 for p in solid))

    def test_desktop_exec_cleanup(self):
        self.assertEqual(apps._command("firefox %u"), "firefox")
        self.assertEqual(apps._command("env A=1 app --new-window %F"), "env A=1 app --new-window")
        self.assertEqual(apps._command('sh -c "echo 100%%" %i'), 'sh -c "echo 100%"')
        self.assertEqual(apps._command("printf %%s"), "printf %s")
        self.assertEqual(apps._command('chrome --app="https://x/caf%C3%A9?q=a%20b" %U'),
                         'chrome --app="https://x/caf%C3%A9?q=a%20b"')
        self.assertIsNone(apps.find_icon("../../etc/passwd", ["/usr/share/icons/hicolor"]))
        self.assertIsNone(apps.find_icon("/etc/passwd", []))


class Config(unittest.TestCase):
    def test_example_roundtrip(self):
        here = os.path.dirname(os.path.dirname(__file__))
        cfg = config.load_config(os.path.join(here, "config.example.toml"))
        self.assertIn("main", cfg["pages"])
        again = config.clean_config(tomllib.loads(config.to_toml(cfg)))
        self.assertEqual(cfg, again)

    def test_gestures_roundtrip(self):
        raw = {"settings": {"double_tap_ms": 5000},
               "pages": {"a": {"keys": {
                   "0": {"label": "P", "keys": "XF86AudioPlay",
                         "double": {"keys": "XF86AudioNext", "label": "dropped", "shift": True},
                         "shifted": {"command": ["a", " ", "b"], "page": "a"}},
                   "1": {"label": "Shift", "shift": True, "command": "dropped",
                         "double": {"keys": "x"}},
                   "2": {"shift": "yes", "double": "not a table", "shifted": {}},
                   "3": {"double": {"brightness": "bright"}}},
                   "strip": {"0": {"label": "S", "shift": True, "double": {"keys": "x"}}}}}}
        cfg = config.clean_config(raw)
        keys = cfg["pages"]["a"]["keys"]
        self.assertEqual(cfg["settings"]["double_tap_ms"], 1000)   # clamped
        self.assertEqual(keys["0"], {"label": "P", "keys": "XF86AudioPlay",
                                     "double": {"keys": "XF86AudioNext"},
                                     "shifted": {"command": ["a", "b"], "page": "a"}})
        self.assertEqual(keys["1"], {"label": "Shift", "shift": True})
        self.assertNotIn("2", keys)
        self.assertNotIn("3", keys)
        self.assertEqual(cfg["pages"]["a"]["strip"]["0"], {"label": "S"})
        text = config.to_toml(cfg)
        self.assertIn("[pages.a.keys.0.double]", text)
        self.assertEqual(config.clean_config(tomllib.loads(text)), cfg)
        self.assertNotIn("double_tap_ms", config.clean_config(
            {"settings": {"double_tap_ms": True}})["settings"])

    def test_nasty_strings(self):
        cfg = {"settings": {}, "pages": {'we"ird [page]\n': {"keys": {"0": {
            "label": 'a"b\\c\n\x7f\u00e9', "command": ["x 'y'", 'z "w"'], "text": "\t\x01"}}}}}
        clean = config.clean_config(cfg)
        self.assertEqual(config.clean_config(tomllib.loads(config.to_toml(clean))), clean)

    def test_save_keeps_mode_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            real, link = os.path.join(tmp, "real.toml"), os.path.join(tmp, "config.toml")
            with open(real, "w") as f:
                f.write("# mine\n")
            os.chmod(real, 0o600)
            os.symlink(real, link)
            config.save_config(link, {"pages": [["b", {}], ["2", {}], ["a", {}]],
                                      "settings": {"brightness": 10 ** 400}})
            self.assertTrue(os.path.islink(link))
            self.assertEqual(os.stat(real).st_mode & 0o777, 0o600)
            self.assertEqual(list(config.load_config(real)["pages"]), ["b", "2", "a"])
            with open(real + ".bak") as f:
                self.assertEqual(f.read(), "# mine\n")
            with self.assertRaises(Exception):
                config.save_config(link, "nope")
            self.assertEqual(sorted(os.listdir(tmp)), ["config.toml", "real.toml", "real.toml.bak"])

    def test_surrogates_and_nul(self):
        cfg = config.clean_config({"pages": {"p\ud800": {"keys": {"0": {
            "label": "a\ud83d", "icon": "a\x00b", "command": "tr\x00ue"}}}}})
        self.assertEqual(cfg["pages"], {"p": {"keys": {"0": {
            "label": "a", "icon": "ab", "command": "true"}}}})

    def test_hostile_types(self):
        raw = {"settings": {"brightness": "high", "bg": 0, "default_page": "mian"},
               "pages": {"main": {"keys": [1, 2], "strip": "x"},
                         "p2": {"keys": {"0": {"font_size": "big", "interval": "fast",
                                               "live": "date", "brightness": "50%",
                                               "icon": 1, "command": 5, "label": True},
                                         "99": {"label": "out of range"}, "x": {}},
                                "strip": {"0": {"command": "rm", "label": "ok"}}},
                         "": {}, "bad": "nope"}}
        cfg = config.clean_config(raw)
        self.assertEqual(cfg["settings"], {"default_page": "main"})
        self.assertEqual(cfg["pages"]["p2"]["keys"], {"0": {"icon": "1", "live": "date"}})
        self.assertEqual(cfg["pages"]["p2"]["strip"], {"0": {"label": "ok"}})
        self.assertEqual(set(cfg["pages"]), {"main", "p2"})
        self.assertEqual(config.clean_config({"settings": "x", "pages": []})["pages"], {"main": {}})


class FakeDock:
    def __init__(self):
        self.images, self.refreshes, self.brightness, self.wakes = [], 0, None, 0
    def set_image_jpeg(self, slot, jpeg, refresh=True): self.images.append(slot)
    def refresh(self): self.refreshes += 1
    def set_brightness(self, v): self.brightness = v
    def wake(self): self.wakes += 1
    def close(self, blank=True): pass


class DaemonLogic(unittest.TestCase):
    def make(self, text):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = os.path.join(self.tmp.name, "c.toml")
        with open(path, "w") as f:
            f.write(text)
        d = daemon.Daemon(path)
        self.assertTrue(d.load_config())
        d.dock = FakeDock()
        return d, path

    def test_pages_and_cache(self):
        d, path = self.make('[pages.a.keys.0]\nlabel="A"\npage="b"\nbrightness="+30"\n'
                            '[pages.b.keys.1]\nlabel="B"\npage="zzz"\n')
        d.draw_page(force=True)
        self.assertEqual(len(d.dock.images), 18)
        d.dock.images.clear()
        d.draw_page()
        self.assertEqual(d.dock.images, [])            # nothing changed, nothing sent
        d.run_actions(0)
        self.assertEqual((d.page, d.dock.brightness), ("b", 90))
        self.assertEqual(sorted(d.dock.images), [0, 1])  # only the tiles that differ
        d.run_actions(1)                                 # unknown page: stay put
        self.assertEqual(d.page, "b")

    def test_application_key(self):
        d, _ = self.make('[pages.a.keys.0]\napp="x.desktop"\n[pages.a.keys.1]\napp="x.desktop"\n'
                         'icon="builtin:star"\n[pages.a.keys.2]\napp="gone.desktop"\n')
        d.apps = {"x.desktop": {"id": "x.desktop", "name": "X App", "command": "xapp --go",
                                "icon_path": None}}
        ran = []
        d._spawn = ran.append
        for slot in (0, 1, 2):
            d.run_actions(slot)
        self.assertEqual(ran, ["xapp --go", "xapp --go"])
        look = d.app
        self.assertEqual(apps.decorate(d.slot_cfg("a", 0), look), ("", "X App"))
        self.assertEqual(apps.decorate(d.slot_cfg("a", 1), look), ("builtin:star", ""))
        self.assertEqual(apps.decorate(d.slot_cfg("a", 2), look), ("", "gone"))
        d.apps["x.desktop"]["icon_path"] = "/some/icon.png"
        self.assertEqual(apps.decorate(d.slot_cfg("a", 0), look), ("/some/icon.png", ""))
        d.draw_page(force=True)          # a missing icon file must not raise

    def gestures(self):
        d, _ = self.make('[settings]\ndouble_tap_ms = 200\n'
                         '[pages.a.keys.0]\ncommand = "tap0"\n'
                         '[pages.a.keys.0.double]\ncommand = "double0"\n'
                         '[pages.a.keys.0.shifted]\ncommand = "shift0"\n'
                         '[pages.a.keys.1]\ncommand = "tap1"\n'
                         '[pages.a.keys.2]\nlabel = "Shift"\nshift = true\n')
        ran = []
        d._spawn = ran.append
        return d, ran

    def test_double_tap(self):
        d, ran = self.gestures()
        t = time.monotonic()
        d.press(1, t)
        self.assertEqual(ran, ["tap1"])                  # no double action: at once
        d.press(0, t)
        self.assertEqual(ran, ["tap1"])                  # waits for a second tap
        d.press(0, t + 0.15)
        self.assertEqual((ran, d.pending), (["tap1", "double0"], None))
        ran.clear()
        d.press(0, t)
        d.press(1, t + 0.05)                             # another key: first was a tap
        self.assertEqual(ran, ["tap0", "tap1"])
        ran.clear()
        d.press(0, t)
        d.press(0, t + 0.3)                              # too slow: two single taps
        self.assertEqual(ran, ["tap0"])
        d.pending = ("a", 0, time.monotonic() - 1)
        d.run_timers()
        self.assertEqual((ran, d.pending), (["tap0", "tap0"], None))

    def test_press_right_after_a_page_switch_tap(self):
        d, _ = self.make('[pages.a.keys.0]\npage = "b"\n[pages.a.keys.0.double]\ncommand = "x"\n'
                         '[pages.a.keys.1]\ncommand = "a1"\n[pages.b.keys.1]\ncommand = "b1"\n')
        ran = []
        d._spawn = ran.append
        t = time.monotonic()
        d.press(0, t)
        d.press(1, t + 0.1)          # meant for page a's key 1, which is no longer shown
        self.assertEqual((d.page, ran), ("b", []))

    def test_single_tap_waits_for_queued_press(self):
        d, ran = self.gestures()
        d.pending = ("a", 0, time.monotonic() - 0.01)
        d.events.put(("key", 0, d.pending[2] - 0.05))   # second tap, stamped in time
        d.run_timers()
        self.assertEqual(ran, [])
        d.step()
        self.assertEqual(ran, ["double0"])

    def test_shift(self):
        d, ran = self.gestures()
        d.draw_page(force=True)
        d.dock.images.clear()
        d.press(2)
        self.assertTrue(d.shift_until)
        self.assertEqual(d.dock.images, [2])             # shift key drawn inverted
        d.press(0)                                       # shifted action, no double wait
        self.assertEqual((ran, d.shift_until, d.pending), (["shift0"], 0.0, None))
        d.press(2); d.press(1)                           # no shifted action: normal tap
        self.assertEqual(ran, ["shift0", "tap1"])
        d.press(2); d.press(2)                           # pressing shift again cancels it
        self.assertEqual(d.shift_until, 0.0)
        d.press(2)
        d.shift_until = time.monotonic() - 1             # times out
        d.run_timers()
        self.assertEqual(d.shift_until, 0.0)
        d.dock.images.clear()
        d.press(0)
        d.press(2)                                       # shift flushes a waiting tap
        self.assertEqual(ran[-1], "tap0")

    def test_bad_reload_keeps_config(self):
        d, path = self.make('[pages.a.keys.0]\nlabel="A"\n')
        with open(path, "w") as f:
            f.write("this is [not toml")
        self.assertFalse(d.load_config())
        self.assertIn("a", d.cfg["pages"])

    def test_reload_repaints_everything(self):
        d, path = self.make('[pages.a.keys.0]\nlabel="A"\n')
        d.draw_page(force=True)
        d.dock.images.clear()
        d.events.put(("reload", None, None))
        d.step()
        self.assertEqual((len(d.dock.images), d.dock.wakes), (18, 1))

    def test_clock_jump_reinitialises(self):
        d, _ = self.make('[pages.a.keys.0]\nlabel="A"\n')
        d.clock_offset -= 3600
        d.step()
        self.assertEqual((len(d.dock.images), d.dock.wakes), (18, 1))

    def test_unloadable_config_values(self):
        d, path = self.make('[pages.a.keys.0]\nlabel="A"\n')
        with open(path, "w") as f:
            f.write('[settings]\nbrightness = 1' + "0" * 400 + '\n[pages.a.keys.0]\n'
                    'icon = "a\\u0000b"\nfont = "/etc/passwd"\nlabel = "x"\n')
        self.assertTrue(d.load_config())
        d.draw_page(force=True)          # must not raise
        self.assertEqual(len(d.dock.images), 18)

    def test_live_event_while_disconnected(self):
        d, _ = self.make('[pages.a.keys.0]\nlive="echo hi"\n')
        d.dock = None
        d.live_busy.add(("a", 0))
        d.events.put(("live", ("a", 0), "hi"))
        d.connect = lambda: False
        d.step()
        self.assertEqual(d.live_busy, set())
        self.assertEqual(d.live_text[("a", 0)], "hi")


    def test_stat_live_skips_the_shell(self):
        d, _ = self.make('[pages.a.keys.0]\nlive="stat:uptime"\nlabel="Since"\n'
                         '[pages.a.keys.1]\nlive="stat:nope"\n')
        d._env = lambda: self.fail("a stat must not start a shell")
        d.poll_live = lambda: None      # its threads would queue events of their own
        for slot in (0, 1):
            c = d.slot_cfg("a", slot)
            d._run_live(("a", slot), c["live"], c.get("label", ""))
            d.step()
        self.assertRegex(d.live_text[("a", 0)], r"^Since\n\d+")
        self.assertEqual(d.live_text[("a", 1)], "?")
        self.assertEqual(d.live_busy, set())


def player(name, status="Stopped", can=True, messenger=False):
    return {"bus": players.PREFIX + name.lower(), "short": name.lower(), "name": name, "desktop": "",
            "status": status, "messenger": messenger,
            "state": {"CanControl": True, "CanPlay": can, "CanPause": can,
                      "CanGoNext": can, "CanGoPrevious": can}}


class Dimming(unittest.TestCase):
    def make(self, settings='dim_after = 1\ndim_brightness = 15\n'):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "c.toml")
        with open(path, "w") as f:
            f.write(f'[settings]\nbrightness = 70\n{settings}'
                    '[pages.a.keys.0]\nbrightness = "-60"\n[pages.a.keys.1]\ncommand = "tap1"\n')
        d = daemon.Daemon(path)
        self.assertTrue(d.load_config())
        d.dock, d.watcher = FakeDock(), object()
        self.ran = []
        d._spawn = self.ran.append
        return d

    def idle(self, d, seconds, touched=None):
        """The watcher says: no input for this long."""
        if touched is not None:
            d.touched = time.monotonic() - touched
        d.handle("idle", d.watcher, time.monotonic() - seconds)

    def test_settings(self):
        clean = lambda **s: config.clean_config({"settings": s})["settings"]
        self.assertEqual(clean(dim_after=5, dim_brightness=20), {
            "dim_after": 5, "dim_brightness": 20, "default_page": "main"})
        self.assertEqual(clean(dim_after=0.004)["dim_after"], 0.1)
        self.assertEqual(clean(dim_after=1e9, dim_brightness=500),
                         {"dim_after": 1440, "dim_brightness": 100, "default_page": "main"})
        for bad in (0, -3, True, "soon", None, float("nan")):
            self.assertNotIn("dim_after", clean(dim_after=bad), bad)
        for bad in (True, "low", None):
            self.assertNotIn("dim_brightness", clean(dim_brightness=bad), bad)
        self.assertEqual(clean(dim_brightness=0)["dim_brightness"], 0)
        text = config.to_toml(config.clean_config({"settings": {"dim_after": 2.5}}))
        self.assertEqual(tomllib.loads(text)["settings"]["dim_after"], 2.5)

    def test_dims_and_comes_back(self):
        d = self.make()
        self.idle(d, 59, touched=500)
        self.assertEqual((d.dimmed, d.dock.brightness), (False, None))
        self.idle(d, 61, touched=30)                 # a key of the dock was used meanwhile
        self.assertFalse(d.dimmed)
        self.idle(d, 61, touched=61)
        self.assertEqual((d.dimmed, d.dock.brightness), (True, 15))
        self.idle(d, 62)
        self.assertEqual(d.dock.brightness, 15)
        self.idle(d, 0.2)                            # the mouse moved
        self.assertEqual((d.dimmed, d.dock.brightness), (False, 70))

    def test_key_press_lights_up_and_works(self):
        d = self.make()
        self.idle(d, 300, touched=300)
        self.assertTrue(d.dimmed)
        d.handle("key", 1, time.monotonic())
        self.assertEqual((d.dimmed, d.dock.brightness, self.ran), (False, 70, ["tap1"]))
        self.idle(d, 301)                            # the desktop saw nothing, the dock did
        self.assertFalse(d.dimmed)
        d.handle("key", 1, None)                     # a release is not a press
        self.idle(d, 400, touched=61)
        self.assertTrue(d.dimmed)

    def test_never_brighter_than_normal(self):
        d = self.make()
        d.handle("key", 0, time.monotonic())         # brightness -60: now 10, below dim_brightness
        self.assertEqual((d.brightness, d.dock.brightness), (10, 10))
        self.idle(d, 300, touched=300)
        self.assertEqual((d.dimmed, d.dock.brightness), (True, 10))
        self.idle(d, 0)
        self.assertEqual(d.dock.brightness, 10)

    def test_default_level_and_off(self):
        d = self.make('dim_after = 0.5\n')
        self.idle(d, 31, touched=31)
        self.assertEqual(d.dock.brightness, 10)
        d = self.make('')
        self.idle(d, 9999, touched=9999)
        self.assertEqual((d.dimmed, d.dock.brightness), (False, None))

    def test_reload_reconnect_and_reinit_keep_the_level(self):
        d = self.make()
        self.idle(d, 300, touched=300)
        d.reinit()
        self.assertEqual(d.dock.brightness, 15)
        with open(d.config_path, "w") as f:
            f.write('[settings]\nbrightness = 70\ndim_after = 1\ndim_brightness = 3\n[pages.a]\n')
        d.handle("reload", None, None)
        self.assertEqual(d.dock.brightness, 3)
        with open(d.config_path, "w") as f:           # switched off while dimmed
            f.write('[settings]\nbrightness = 70\n[pages.a]\n')
        d.handle("reload", None, None)
        d.update_dim()
        self.assertEqual((d.dimmed, d.dock.brightness), (False, 70))

    def test_silent_or_ended_watcher_lights_up(self):
        d = self.make()
        self.idle(d, 300, touched=300)
        self.assertTrue(d.dimmed)
        d.idle_heard -= daemon.IDLE_STALE + 1        # it hangs
        d.update_dim()
        self.assertEqual((d.dimmed, d.dock.brightness), (False, 70))
        self.idle(d, 300)
        self.assertTrue(d.dimmed)
        with mock.patch.object(daemon, "log") as log:
            d.handle("idle", object(), time.monotonic())        # from a watcher long gone
            self.assertTrue(d.dimmed)
            watcher = d.watcher
            d.handle("idle-end", watcher, "no X display")
            self.assertEqual((d.dimmed, d.dock.brightness, d.watcher), (False, 70, None))
            d.handle("idle-end", watcher, "no X display")
            d._watcher_failed("no X display")
            said = [c.args[0] for c in log.call_args_list if "no X display" in c.args[0]]
            self.assertEqual(len(said), 1)

    def test_watcher_process(self):
        d = self.make()
        d.watcher = None
        fake = os.path.join(os.path.dirname(d.config_path), "streamdock")
        os.mkdir(fake)
        open(os.path.join(fake, "__init__.py"), "w").close()
        with open(os.path.join(fake, "idle.py"), "w") as f:
            f.write('import sys, time\nprint(120000, flush=True)\nprint("junk", flush=True)\n'
                    'time.sleep(float(sys.argv[1]) if len(sys.argv) > 1 else 30)\n'
                    'print("error: gone", flush=True)\n')
        d.touched -= 500
        with mock.patch.object(idle, "__file__", os.path.join(fake, "idle.py")), \
                mock.patch.object(daemon, "log"):
            d.watch_idle()
            proc = d.watcher
            self.assertIsNotNone(proc)
            d.watch_idle()
            self.assertIs(d.watcher, proc)           # one is enough
            d.handle(*d.events.get(timeout=10))
            self.assertEqual((d.dimmed, d.dock.brightness), (True, 15))
            d.cfg["settings"].pop("dim_after")       # switched off: it is stopped
            d.watch_idle()
            d.update_dim()
            self.assertEqual((d.watcher, d.dimmed, d.dock.brightness), (None, False, 70))
            self.assertEqual(proc.wait(timeout=10), -15)
            kind, a, _ = d.events.get(timeout=10)
            self.assertEqual((kind, a), ("idle-end", proc))
            d.handle(kind, a, _)                     # not ours any more: nothing happens
            self.assertEqual(d.watcher_error, "")
            proc.stdout.close()

    def test_reader(self):
        with mock.patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland"}), \
                mock.patch.object(idle, "x11_reader", side_effect=AssertionError), \
                mock.patch.object(idle, "wayland_reader", side_effect=idle.IdleError("no")), \
                mock.patch.object(idle, "bus_reader", return_value=lambda: 7):
            self.assertEqual(idle.reader()(), 7)
        env = {k: v for k, v in os.environ.items()
               if k not in ("WAYLAND_DISPLAY", "XDG_SESSION_TYPE")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(idle, "x11_reader", side_effect=idle.IdleError("no X display")), \
                mock.patch.object(idle, "bus_reader", side_effect=idle.IdleError("no monitor")):
            with self.assertRaisesRegex(idle.IdleError, "no X display; no monitor"):
                idle.reader()
        done = mock.Mock(returncode=0, stdout="t 4321\n", stderr="")
        with mock.patch.object(idle.subprocess, "run", return_value=done) as run:
            self.assertEqual(idle.bus_reader()(), 4321)
            self.assertIn("org.gnome.Mutter.IdleMonitor", run.call_args.args[0])
        failed = mock.Mock(returncode=1, stdout="", stderr="Call failed: no such name\n")
        with mock.patch.object(idle.subprocess, "run", return_value=failed):
            with self.assertRaises(idle.IdleError):
                idle.bus_reader()


    def compositor(self, globals_, answer=None, version=3):
        """A pretend Wayland compositor on a socket; returns (environment, what it got, its end)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        srv = socket.socket(socket.AF_UNIX)
        self.addCleanup(srv.close)
        srv.bind(os.path.join(tmp.name, "wayland-7"))
        srv.listen(1)
        got, ends = [], []

        def msg(obj, opcode, body=b""):
            return struct.pack("=II", obj, (8 + len(body)) << 16 | opcode) + body

        def text(s):
            b = s.encode() + b"\0"
            return struct.pack("=I", len(b)) + b + b"\0" * (-len(b) % 4)

        def serve():
            c = srv.accept()[0]
            ends.append(c)
            self.addCleanup(c.close)
            buf = b""
            while True:
                try:
                    data = c.recv(4096)
                except OSError:
                    return
                if not data:
                    return
                buf += data
                while len(buf) >= 8:
                    obj, word = struct.unpack_from("=II", buf)
                    if len(buf) < word >> 16:
                        break
                    body, buf = buf[8:word >> 16], buf[word >> 16:]
                    got.append((obj, word & 0xFFFF, body))
                    if (obj, word & 0xFFFF) == (1, 1):          # get_registry
                        out = b"".join(msg(2, 0, struct.pack("=I", n) + text(i) + struct.pack("=I", version))
                                       for n, i in globals_)
                        c.sendall(out[:11])                     # arrives in pieces
                        time.sleep(0.05)
                        c.sendall(out[11:])
                    elif (obj, word & 0xFFFF) == (1, 0):        # sync
                        new, = struct.unpack("=I", body)
                        if answer and new == 7:
                            c.sendall(answer(msg, text))
                        c.sendall(msg(new, 0, struct.pack("=I", 0)))
        threading.Thread(target=serve, daemon=True).start()
        env = {"XDG_RUNTIME_DIR": tmp.name, "WAYLAND_DISPLAY": "wayland-7"}
        return env, got, ends, msg

    def test_wayland(self):
        env, got, ends, msg = self.compositor([(1, "wl_compositor"), (9, "wl_seat"),
                                               (12, "ext_idle_notifier_v1"), (13, "wl_seat")])
        with mock.patch.dict(os.environ, env):
            w = idle.Wayland()
        self.addCleanup(w.sock.close)
        bind = lambda n, i, new, v: struct.pack("=II", n, len(i) + 1) + i.encode().ljust(
            -(-(len(i) + 1) // 4) * 4, b"\0") + struct.pack("=II", v, new)
        # version 2 of 3 on offer, and with it the request that goes by input alone
        self.assertEqual(got[2:5], [(2, 0, bind(9, "wl_seat", 4, 1)),
                                    (2, 0, bind(12, "ext_idle_notifier_v1", 5, 2)),
                                    (5, 2, struct.pack("=III", 6, 1000, 4))])
        env1, got1, _, _ = self.compositor([(9, "wl_seat"), (12, "ext_idle_notifier_v1")], version=1)
        with mock.patch.dict(os.environ, env1):
            self.addCleanup(idle.Wayland().sock.close)
        self.assertEqual(got1[2:5], [(2, 0, bind(9, "wl_seat", 4, 1)),
                                     (2, 0, bind(12, "ext_idle_notifier_v1", 5, 1)),
                                     (5, 1, struct.pack("=III", 6, 1000, 4))])
        self.assertEqual(w.read(), 0)
        ends[0].sendall(msg(4, 0, struct.pack("=I", 3)) + msg(6, 0))    # seat news, then idled
        time.sleep(0.3)
        self.assertTrue(1000 <= w.read() < 3000)
        time.sleep(0.2)
        self.assertGreaterEqual(w.read(), 1150)
        ends[0].sendall(msg(6, 1))                                      # resumed
        time.sleep(0.2)
        self.assertEqual(w.read(), 0)
        ends[0].shutdown(socket.SHUT_RDWR)
        time.sleep(0.2)
        with self.assertRaisesRegex(idle.IdleError, "went away"):
            w.read()

    def test_wayland_without_it(self):
        env, *_ = self.compositor([(1, "wl_compositor"), (9, "wl_seat")])
        with mock.patch.dict(os.environ, env):
            with self.assertRaisesRegex(idle.IdleError, "does not offer"):
                idle.Wayland()
        env, *_ = self.compositor(
            [(9, "wl_seat"), (12, "ext_idle_notifier_v1")],
            lambda msg, text: msg(1, 0, struct.pack("=II", 5, 0) + text("invalid seat")))
        with mock.patch.dict(os.environ, env):
            with self.assertRaisesRegex(idle.IdleError, "invalid seat"):
                idle.Wayland()
        with mock.patch.dict(os.environ, {**env, "WAYLAND_DISPLAY": "nothing-there"}):
            with self.assertRaisesRegex(idle.IdleError, "Wayland: "):
                idle.Wayland()


    def test_one_slow_answer_is_forgiven(self):
        answers = iter([5, idle.IdleError("slow"), 7, idle.IdleError("gone")])
        clock = [0.0]

        def read():
            a = next(answers, idle.IdleError("gone"))
            if isinstance(a, Exception):
                raise a
            return a

        def sleep(s):
            clock[0] += 1.5
        out = io.StringIO()
        with mock.patch.object(idle, "reader", return_value=read), \
                mock.patch.object(idle.time, "sleep", sleep), \
                mock.patch.object(idle.time, "monotonic", lambda: clock[0] + 100), \
                mock.patch("sys.stdout", out):
            self.assertEqual(idle.main(), 3)
        self.assertEqual(out.getvalue().split("\n")[:3], ["5", "7", "error: gone"])
        self.assertGreater(clock[0], idle.PATIENCE)


class Players(unittest.TestCase):
    def test_automatic_choice(self):
        viber = player("ViberPC", can=False, messenger=True)
        aud, vlc = player("Audacious", "Paused"), player("VLC", "Playing")
        pick = lambda *a, **k: (players.choose(*a, **k) or {}).get("name")
        self.assertEqual(pick([viber, aud, vlc], "next"), "VLC")
        self.assertEqual(pick([viber, aud], "play-pause"), "Audacious")
        self.assertIsNone(pick([viber], "play-pause"))
        two = [player("A"), player("B")]
        self.assertEqual(pick(two, "play-pause", last=two[1]["bus"]), "B")
        voice = player("Telegram", "Playing", messenger=True)
        self.assertEqual(pick([voice, aud], "play-pause"), "Audacious")
        self.assertEqual(pick([voice, aud], "play-pause", ignore_messengers=False), "Telegram")
        self.assertEqual(pick([voice, vlc], "next", target="telegram"), "Telegram")
        self.assertIsNone(pick([vlc], "next", target="Audacious"))
        slack = player("Chromium", "Playing", can=False, messenger=True)
        browser = {**player("Chromium"), "bus": players.PREFIX + "chromium.instance2"}
        self.assertIs(players.choose([slack, browser], "next", "Chromium"), browser)
        self.assertIs(players.choose([slack], "next", "Chromium"), slack)

    def test_installed_players(self):
        app = lambda i, name, media: {"id": i + ".desktop", "name": name, "media": media}
        installed = [app("firefox", "Firefox Web Browser", "browser"), app("gimp", "GIMP", ""),
                     app("org.videolan.VLC", "VLC media player", "player"),
                     app("chromium", "Chromium", "browser")]
        fox = {**player("Mozilla Firefox"), "short": "firefox"}
        vlc = {**player("VLC"), "bus": "x.vlc"}
        viber = {**player("ViberPC", messenger=True), "short": "chromium"}
        mpv = player("mpv")
        seen = {o["name"]: (o["kind"], o["running"])
                for o in players.overview([fox, viber, mpv], installed)}
        self.assertEqual(seen, {
            "Firefox Web Browser": ("browser", True), "VLC media player": ("player", False),
            "Chromium": ("browser", False), "ViberPC": ("other", True), "mpv": ("other", True)})
        for target, want in (("Firefox Web Browser", fox), ("VLC media player", vlc),
                             ("vlc", vlc), ("Chromium", None), ("GIMP", None)):
            self.assertIs(players.choose([fox, viber, vlc], "next", target,
                                         installed=installed), want, target)

    def test_program_ids(self):
        self.assertEqual(players._ids("com.brave.Browser.desktop"), {"com.brave.browser"})
        self.assertIn("chrome", players._ids("google-chrome.desktop"))
        self.assertIn("vlc", players._ids("org.videolan.VLC"))

    def test_media_kind(self):
        for cats, want in (("AudioVideo;Audio;Player;", "player"), ("Network;WebBrowser;", "browser"),
                           ("AudioVideo;AudioVideoEditing;", ""), ("Game;Player;", ""), ("Settings;WebBrowser;", ""), ("", "")):
            self.assertEqual(apps._media_kind({"Categories": cats}), want)
        self.assertEqual(apps._media_kind({"Categories": "WebBrowser;", "Name": "Tor Settings"}), "")

    def test_messenger_names(self):
        for names in (["ViberPC", "chromium"], ["Telegram Desktop"], ["Chromium", "slack"],
                      ["org.telegram.desktop"], ["Discord"]):
            self.assertTrue(players.is_messenger(*names), names)
        for names in (["Audacious"], ["Mozilla Firefox"], ["io.elementary.music"], ["Spotify"]):
            self.assertFalse(players.is_messenger(*names), names)

    def test_config_values(self):
        clean = lambda v: config.clean_slot({"media": v}).get("media")
        for ok in ("next", "play-pause@Audacious", "stop@Some Player"):
            self.assertEqual(clean(ok), ok)
        for bad in ("", "eject", "next@", "Next", 3):
            self.assertIsNone(clean(bad), bad)
        c = config.clean_config({"settings": {"ignore_messengers": False}, "pages": {
            "m": {"keys": {"0": {"double": {"media": "next@VLC"}}}}}})
        self.assertEqual(config.clean_config(tomllib.loads(config.to_toml(c))), c)
        self.assertNotIn("ignore_messengers", config.clean_config(
            {"settings": {"ignore_messengers": "no"}})["settings"])

    def test_daemon_sends_or_falls_back(self):
        d = daemon.Daemon("/nonexistent")
        calls = []
        d._env = lambda: {}
        d._xdotool = lambda *a, **k: calls.append(a[-1])
        real = players.list_players, players.send
        self.addCleanup(lambda: (setattr(players, "list_players", real[0]),
                                 setattr(players, "send", real[1])))
        players.send = lambda p, action, env=None: calls.append((p["name"], action))
        def press(value, *running):
            players.list_players = lambda env=None: list(running)
            calls.clear()
            d._media(0, value)
            d.jobs.get_nowait()()
            return list(calls)
        self.assertEqual(press("next", player("Audacious")), [("Audacious", "next")])
        self.assertEqual(press("next"), ["XF86AudioNext"])
        self.assertEqual(press("next", player("ViberPC", can=False, messenger=True)), [])
        self.assertEqual(press("next@VLC"), [])


class Songs(unittest.TestCase):
    def setUp(self):
        self.running = []
        old = players.list_players, players._last_playing
        players.list_players = lambda env=None: self.running
        def restore():
            players.list_players, players._last_playing = old
            players._song_cache = (-10.0, [])
        self.addCleanup(restore)

    def read(self, spec, *running, title=""):
        self.running, players._song_cache = list(running), (-10.0, [])
        return stats.read(spec, title)

    def song(self, name, status, messenger=False, **meta):
        p = player(name, status, messenger=messenger)
        p["state"]["Metadata"] = {"xesam:" + k: {"type": "s", "data": v} for k, v in meta.items()}
        return p

    def test_song(self):
        a = self.song("Audacious", "Paused", title="Stuck", artist=["Caro", "Emerald"], album="X")
        v = self.song("VLC", "Playing", url="file:///m/My%20Tune.mp3")
        voice = self.song("Telegram", "Playing", True, title="Voice message")
        self.assertEqual(self.read("stat:song", a), "Caro, Emerald\nStuck")
        self.assertEqual(self.read("stat:song-album", a), "X")
        self.assertEqual(self.read("stat:song", a, title="Now"), "Now\nCaro, Emerald\nStuck")
        self.assertEqual(self.read("stat:song", a, v, voice), "My Tune")
        self.assertEqual(self.read("stat:song-title:audacious", a, v), "Stuck")
        self.assertEqual(self.read("stat:song", voice), "\u266a")
        self.assertEqual(self.read("stat:song", self.song("VLC", "Stopped", title="Old")), "\u266a")
        odd = player("Odd", "Playing"); odd["state"]["Metadata"] = ["junk"]
        self.assertEqual(self.read("stat:song", odd), "\u266a")

    def test_wrapping(self):
        for text in ("Love", "Caro Emerald\nStuck", "Deleted Scenes From The Cutting Room Floor " * 2,
                     "Donaudampfschifffahrtsgesellschaft", "x" * 120, "w " * 60, ""):
            for count in (1, 2, 3):
                tiles, size = wrap_tiles(text, count, 72, 72)
                self.assertEqual(len(tiles), count)
                got = "".join("".join(tiles).split())
                if count > 1 or len(text) < 60:
                    self.assertEqual(got, "".join(text.split()), text)
                self.assertTrue(9 <= size <= 24)
        tiles, _ = wrap_tiles("word " * 500, 3, 72, 72)
        self.assertTrue(tiles[-1].endswith("\u2026"))
        for ch in "ilW.":                                # cut, but still filling the tile
            self.assertGreaterEqual(wrap_tiles(ch * 400, 1, 77, 77)[0][0].count("\n"), 4)
        self.assertEqual(wrap_tiles("Love", 3, 72, 72)[0], ["", "Love", ""])

    def test_song_tiles(self):
        song = {"title": "T", "artist": "A", "album": "", "art": Image.new("RGB", (300, 200), "red")}
        for kind, n in (("cover", 1), ("song", 1), ("album", 1), ("cover-song", 3), ("song-wide", 3)):
            for art in (song["art"], None):
                tiles = render_song(kind, {**song, "art": art}, 80)
                self.assertEqual([t.size for t in tiles], [(80, 80)] * n, kind)
        self.assertEqual(render_song("cover", song, 80)[0].getpixel((0, 0)), (255, 0, 0))

    def test_long_titles_and_other_scripts(self):
        a = self.song("A", "Playing", title="x " * 5000)
        self.read("stat:song", a)
        self.assertLessEqual(len(players.now_playing()["title"]), 200)
        self.assertEqual(render.font_for("plain", "Some Font"), "Some Font")
        for text in ("\u591c\u306b\u99c6\u3051\u308b", "\u0639\u0645\u0631\u0648", "\u0110or\u0111e"):
            render_song("song", {"title": text, "artist": "", "album": "", "art": None}, 80)
            Banner({"artist": text, "title": text}, [85] * 5 + [80]).frame(0)

    def test_cover_retry_and_write_error(self):
        d = daemon.Daemon("/nonexistent")
        d.cfg = {"settings": {"song_banner": "top", "default_page": "a"}, "pages": {"a": {}}}
        d.page, d.dock = "a", FakeDock()
        old = players.load_art
        self.addCleanup(setattr, players, "load_art", old)
        tries = []
        players.load_art = lambda url: tries.append(url)
        a = self.song("Audacious", "Playing", title="T")
        a["state"]["Metadata"]["mpris:artUrl"] = {"type": "s", "data": "https://example.invalid/c"}
        def poll():
            self.running, players._song_cache, d.song_due = [a], (-10.0, []), 0.0
            d.poll_song()
            d.handle(*d.events.get(timeout=5))
        poll(); poll()
        self.assertEqual(len(tries), 1)
        d.art_retry = time.monotonic() - 1
        poll(); poll()
        self.assertEqual(len(tries), 2)
        players.load_art = lambda url: Image.new("RGB", (9, 9))
        d.art_retry = time.monotonic() - 1
        poll()
        self.assertTrue(d.song["art"])
        self.assertEqual(d.art_retry, 0.0)
        def broken(*a, **k):
            raise OSError(110, "timeout")
        d.dock.set_image_jpeg, d.banner_song = broken, None
        d.stop_banner(); d.sent.clear()                 # nothing of it on the dock yet
        with self.assertRaises(OSError):                # so that the main loop reconnects
            d.start_banner()

    def test_banner_frames(self):
        sizes = [85] * 5 + [80]
        short = Banner({"artist": "Caro Emerald", "title": "Stuck"}, sizes)
        self.assertEqual((short.scroll, short.seconds), (0, Banner.STILL))
        self.assertEqual([i.size for i in short.frame(0)], [(s, s) for s in sizes])
        long = Banner({"artist": "A", "title": "very long title " * 8}, sizes)
        self.assertGreater(long.scroll, 1)
        self.assertLessEqual(long.scroll, Banner.MAX_SCROLL)
        same = lambda a, b: all(x.tobytes() == y.tobytes() for x, y in zip(a, b))
        self.assertFalse(same(long.frame(0), long.frame(long.HOLD + long.scroll / 2)))
        self.assertTrue(same(long.frame(long.HOLD + long.scroll), long.frame(long.seconds + 9)))
        Banner({"artist": "", "title": "x"}, sizes).frame(1)

    def test_banner_on_the_dock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.toml")
            with open(path, "w") as f:
                f.write('[settings]\nsong_banner = "bottom"\n[pages.a.keys.11]\nlabel = "play"\n'
                        'command = "x"\n[pages.b.keys.0]\nlabel = "b"\n')
            d = daemon.Daemon(path)
            self.assertTrue(d.load_config())
        self.assertEqual(d.cfg["settings"]["song_banner"], "bottom")
        ran = []
        d._spawn = ran.append
        d.dock = FakeDock()
        d.draw_page(force=True)
        normal, row = dict(d.sent), {10, 11, 12, 13, 14, 17}
        changed = lambda: {s for s in normal if d.sent[s] != normal[s]}
        song = lambda title: d.handle("song", (title,), {
            "title": title, "artist": "A", "album": "", "art": None})
        song("one")
        self.assertLessEqual(changed(), row)
        self.assertTrue(d.banner and changed())
        d.draw_slot(11)                                 # a live value does not break it
        self.assertEqual(d.sent[11], d.banner_tiles[11])
        d.handle("key", 11, time.monotonic())           # the press runs and ends it
        self.assertEqual((ran, d.banner, changed()), (["x"], None, set()))
        d.handle("song", None, {}); song("one")         # paused and resumed: not again
        self.assertIsNone(d.banner)
        song("two " * 60)
        d.banner_at -= d.banner.HOLD + 1; d.banner_next = 0
        d.run_timers()
        self.assertLessEqual(d.next_timer(), daemon.FRAME)
        d.banner_at -= 100; d.banner_next = 0
        d.run_timers()
        self.assertEqual((d.banner, changed()), (None, set()))
        song("three")
        d.switch_page("b")
        self.assertIsNone(d.banner)
        d.drop()

    def test_cover_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a b.png")
            Image.new("RGB", (20, 20), "red").save(path)
            url = "file://" + path.replace(" ", "%20")
            self.assertEqual(players.load_art(url).size, (20, 20))
            self.assertEqual(len(players.art_stamp(url)), 3)
        for bad in (url, "", "http://localhost/x.png", "file:///etc/hostname", "data:x"):
            self.assertIsNone(players.load_art(bad), bad)

    def test_dock_while_music_plays(self):
        text = """[pages.a.strip.0]
label = "clock"
playing = "cover-song"
[pages.a.strip.1]
label = "date"
playing = "song-wide"
[pages.a.keys.3]
playing = "bogus"
[pages.b.keys.0]
label = "x"
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.toml")
            with open(path, "w") as f:
                f.write(text)
            d = daemon.Daemon(path)
            self.assertTrue(d.load_config())
        self.assertEqual(d.slot_cfg("a", 16)["playing"], "song")    # only strip.0 is wide
        self.assertEqual(d.slot_cfg("a", 3), {})
        self.assertEqual(config.clean_config(tomllib.loads(config.to_toml(d.cfg))), d.cfg)
        d.dock = FakeDock()
        d.draw_page(force=True)
        normal = dict(d.sent)

        def look(*running):
            self.running, players._song_cache, d.song_due = list(running), (-10.0, []), 0.0
            d.dock.images.clear()
            d.poll_song()
            d.handle(*d.events.get(timeout=5))
            return d.dock.images[:]
        a = self.song("Audacious", "Playing", title="Stuck", artist="Caro Emerald")
        self.assertEqual(look(), [])
        self.assertEqual(look(a), [15, 16])             # artist, title; S2 stays empty
        self.assertEqual(look(a), [])                   # same song: nothing to send
        a["status"] = "Paused"
        self.assertEqual(look(a), [15, 16])
        self.assertEqual(d.sent, normal)                # back to the clock
        d.switch_page("b")
        d.poll_song()                                   # this page does not show songs
        self.assertFalse(d.song_busy)


class Stats(unittest.TestCase):
    def test_every_stat_reads(self):
        for name, (title, _, every) in stats.STATS.items():
            if name.startswith("song"):
                continue        # see Songs
            out = stats.read("stat:" + name)
            self.assertTrue(out.startswith(title + "\n"), out)
            self.assertLessEqual(len(out.split("\n")), 2)
            self.assertGreaterEqual(every, 1)
        self.assertEqual(set(stats.STATS), set(stats._READERS))
        for name in ("cpu", "ram", "swap", "disk"):
            self.assertRegex(stats.read("stat:" + name), r"^\w+\n(\d|[1-9]\d|100)%$")
        self.assertRegex(stats.read(" STAT:Disk-Free : / "), r"^Free\n\d+(\.\d)?[BKMGTP]$")
        self.assertRegex(stats.read("stat:net-down:lo"), r"^Down\n\d+(\.\d)?[BKMGTP]/s$")

    def test_titles_and_failures(self):
        self.assertTrue(stats.read("stat:ram", "Mem").startswith("Mem\n"))
        self.assertTrue(stats.read("stat:disk:" + tempfile.gettempdir()).startswith(
            os.path.basename(tempfile.gettempdir()) + "\n"))
        self.assertEqual(stats.read("stat:"), "?")
        self.assertEqual(stats.read("stat:bogus:arg"), "?")
        self.assertEqual(stats.read("stat:disk:/no/such/dir"), "dir\n?")
        self.assertEqual(stats.read("stat:net-up:nosuchif0"), "Up\n?")
        self.assertEqual(stats.read("stat:temp:nosuchsensor"), "Temp\n?")
        self.assertTrue(stats.is_stat(" Stat:cpu"))
        for spec in ("date", "stat cpu", "", None, 5):
            self.assertFalse(stats.is_stat(spec))

    def test_sizes(self):
        self.assertEqual([stats._size(n) for n in (0, 999, 1500, 5 * 2**20, 999.7 * 2**20,
                                                   64 * 2**30, 1.5 * 2**40, -3)],
                         ["0B", "999B", "1K", "5.0M", "1.0G", "64G", "1.5T", "0B"])

    def test_cpu_uses_the_previous_sample(self):
        readings = iter([(1000, 500), (1400, 600)])
        orig, stats._cpu_times = stats._cpu_times, lambda: next(readings)
        self.addCleanup(setattr, stats, "_cpu_times", orig)
        self.addCleanup(stats._samples.clear)
        stats._samples["cpu"] = (stats.time.monotonic() - 2, (600, 400), None)
        self.assertEqual(stats.read("stat:cpu"), "CPU\n75%")    # 400 ticks, 100 idle
        self.assertEqual(stats.read("stat:cpu"), "CPU\n75%")    # same moment: same answer
        stats._samples["cpu"] = (stats.time.monotonic() - 1, (1400, 600), None)
        readings = iter([(1400, 600)])
        self.assertEqual(stats.read("stat:cpu"), "CPU\n0%")     # no ticks at all
        stats._samples["cpu"] = (stats.time.monotonic() - 60, (0, 0), None)
        readings = iter([(2000, 1000), (2100, 1090)])
        self.assertEqual(stats.read("stat:cpu", max_age=5), "CPU\n10%")  # too old: fresh window

    def test_sensor_order_and_stuck_disk(self):
        names = ["hwmon10/temp1_input", "hwmon2/temp10_input", "hwmon2/temp1_input"]
        self.assertEqual(sorted(names, key=stats._num_key),
                         ["hwmon2/temp1_input", "hwmon2/temp10_input", "hwmon10/temp1_input"])
        stats._stuck.add("/")
        self.addCleanup(stats._stuck.discard, "/")
        self.assertEqual(stats.read("stat:disk"), "Disk\n?")
        stats._stuck.discard("/")
        self.assertRegex(stats.read("stat:disk"), r"^Disk\n\d+%$")


class Status(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "status.json")
        self.devices, self.service = [], "inactive"
        for name, value in (("status_path", lambda: self.path), ("find_devices", lambda: self.devices),
                            ("service_state", lambda: self.service)):
            p = mock.patch.object(status, name, value)
            p.start()
            self.addCleanup(p.stop)
        # the test runner is not called streamdock, so let any live process count
        self.alive = mock.patch.object(status, "read", self.read)
        self.alive.start()
        self.addCleanup(self.alive.stop)

    def read(self, path):
        try:
            with open(path) as f:
                return json.load(f)
        except OSError:
            return None

    def state(self):
        return status.check()["state"]

    def test_without_a_daemon(self):
        for service, state in (("inactive", "stopped"), ("", "stopped"), ("failed", "failing"),
                               ("activating", "failing"), ("missing", "missing"), ("active", "silent")):
            self.service = service
            self.assertEqual(self.state(), state)

    def test_with_a_daemon(self):
        status.write(self.path, "waiting")
        self.assertEqual(self.state(), "waiting")
        self.devices = ["/dev/null"]                    # just plugged in, may be opened
        self.assertEqual(self.state(), "connecting")
        status.write(self.path, "error", error="device is locked by another process")
        self.assertEqual((self.state(), status.check()["hint"]),
                         ("error", "device is locked by another process"))
        self.devices = ["/nonexistent"]                 # may not be opened
        with mock.patch.object(status, "RULE_DIRS", ("/nonexistent",)):
            self.assertIn("missing", status.check()["hint"])
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, status.RULE), "w").close()
            with mock.patch.object(status, "RULE_DIRS", (d,)):
                self.assertIn("udevadm", status.check()["command"])
        status.write(self.path, "connected", firmware=None)
        self.assertEqual(self.state(), "connected")
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["status.json"])

    def test_stale_or_broken_file(self):
        self.alive.stop()
        try:
            self.assertIsNone(status.read(self.path))
            for text in ("", "[]", "{}", '{"pid": "x"}', '{"pid": 1}', '{"pid": 999999999}'):
                with open(self.path, "w") as f:
                    f.write(text)
                self.assertIsNone(status.read(self.path), text)
                status.remove(self.path)                # not ours: left alone
                self.assertTrue(os.path.exists(self.path))
            status.write(self.path, "waiting")
            status.remove(self.path)
            self.assertFalse(os.path.exists(self.path))
        finally:
            self.alive.start()

    def test_daemon_reports(self):
        d = daemon.Daemon("unused")
        d.report("waiting")                             # no path, as in the other tests: no file
        self.assertFalse(os.path.exists(self.path))
        d.status_path = self.path
        with mock.patch.object(daemon, "find_devices", lambda: []):
            d.connect()
        self.assertEqual(self.read(self.path)["state"], "waiting")
        dock = mock.Mock(path="/dev/x")
        dock.firmware_version.return_value = "V1"
        with mock.patch.object(daemon, "find_devices", lambda: ["/dev/x"]), \
                mock.patch.object(daemon, "StreamDock", lambda: dock):
            self.assertTrue(d.connect())
        self.assertEqual((self.read(self.path)["state"], self.read(self.path)["firmware"]), ("connected", "V1"))
        d.drop()
        self.assertEqual(self.read(self.path)["state"], "waiting")
        with mock.patch.object(daemon, "find_devices", lambda: ["/dev/x"]), \
                mock.patch.object(daemon, "StreamDock", side_effect=OSError("busy")):
            self.assertFalse(d.connect())
        self.assertEqual(self.read(self.path)["error"], "busy")

    def test_status_file_is_restored(self):
        d = daemon.Daemon("unused")
        d.status_path = self.path
        d.report("connected", firmware="V1")
        os.unlink(self.path)                            # a second daemon came and went
        d.flush_status()
        self.assertEqual(self.read(self.path)["state"], "connected")
        with mock.patch.object(status, "write", side_effect=OSError("full")):
            d.report("waiting")
            d.flush_status()
        self.assertEqual(self.read(self.path)["state"], "connected")
        d.flush_status()                                # there is room again
        self.assertEqual(self.read(self.path)["state"], "waiting")
        with mock.patch.object(status, "write") as write:
            d.flush_status()
        write.assert_not_called()                       # nothing to do

    def test_typed_text_stays_out_of_the_log(self):
        d, logged = daemon.Daemon("unused"), []
        d._xdotool("type", "--", "hunter2")
        with mock.patch.object(daemon.shutil, "which", lambda c: "/bin/" + c), \
                mock.patch.object(daemon.subprocess, "run",
                                  side_effect=daemon.subprocess.TimeoutExpired(["xdotool", "hunter2"], 5)), \
                mock.patch.object(daemon, "log", logged.append):
            d.jobs.get()()
        self.assertEqual(logged, ["xdotool type timed out"])
        line = json.dumps({"MESSAGE": "12:00:01 xdotool failed: Command '['xdotool', 'hunter2']' timed out",
                           "__REALTIME_TIMESTAMP": "1700000000000000"})
        self.assertNotIn("hunter2", status._journal_line(line))     # written by an older version

    def test_home_folder_spellings(self):
        with mock.patch.object(os.path, "expanduser", lambda p: "/var/home/al"):
            self.assertEqual(status._private("/var/home/al/x /home/al/y '/home/al'. /home/al. /home/al2 /home/al.old"),
                             "~/x ~/y '~'. ~. /home/al2 /home/al.old")

    def test_report_hides_names(self):
        home = os.path.expanduser("~")
        entries = [{"MESSAGE": f"12:00:01 config error ({home}/.config/x): bad", "_HOSTNAME": "secret-host"},
                   {"MESSAGE": list(b"raw \xff")}, {"MESSAGE": None}, {"MESSAGE": f"{home}2/x"}]
        journal = "\n".join(json.dumps({**e, "__REALTIME_TIMESTAMP": "1700000000000000"})
                            for e in entries) + "\nnot json\n"
        with mock.patch.object(status, "_output", lambda *cmd: journal):
            text = status.report()
        self.assertIn(" config error (~/.config/x): bad", text)
        self.assertNotIn("12:00:01", text)
        self.assertIn("raw \ufffd", text)
        self.assertIn(f"{home}2/x", text)               # another folder, not ours
        self.assertNotIn("secret-host", text)
        with mock.patch.object(status, "_output", lambda *cmd: ""):
            self.assertIn("No log found", status.report())


class Gui(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = os.path.join(self.tmp.name, "config.toml")
        self.srv = gui.make_server(self.cfg)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def call(self, path, data=None, token=True, host=None):
        req = urllib.request.Request(self.base + path, data=data)
        if token:
            req.add_header("X-Token", self.srv.token)
        if host:
            req.add_header("Host", host)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_auth(self):
        self.assertEqual(self.call("/api/config", token=False)[0], 403)
        self.assertEqual(self.call("/", token=False)[0], 403)
        self.assertEqual(self.call("/api/config", host="evil.example:80")[0], 403)
        self.assertEqual(self.call("/api/config", data=b"{}", token=False)[0], 403)
        # the token in the query string opens the page but must not authorise writes
        self.assertEqual(self.call(f"/?t={self.srv.token}", token=False)[0], 200)
        self.assertEqual(self.call(f"/api/config?t={self.srv.token}", data=b"{}",
                                   token=False)[0], 403)
        self.assertFalse(os.path.exists(self.cfg))

    def test_stat_preview_and_list(self):
        listed = json.loads(self.call("/api/icons")[1])["stats"]
        self.assertIn({"id": "stat:cpu", "name": "CPU usage", "interval": 2}, listed)
        shots = []
        for slot in ({"live": "stat:uptime"}, {"live": "stat:uptime", "label": "x"},
                     {"live": "date"}):
            code, png = self.call("/api/preview", json.dumps({"key": slot}).encode())
            self.assertEqual(code, 200)
            Image.open(io.BytesIO(png)).verify()
            shots.append(png)
        self.assertEqual(len(set(shots)), 3)

    def test_device_and_log(self):
        for path in ("/api/device", "/api/log"):
            self.assertEqual(self.call(path, token=False)[0], 403)
        with mock.patch.object(status, "check", lambda: {"text": "Connected", "state": "connected"}), \
                mock.patch.object(status, "_output", lambda *cmd: ""):
            self.assertEqual(json.loads(self.call("/api/device")[1])["text"], "Connected")
            self.assertIn("Dock: Connected", json.loads(self.call("/api/log")[1])["log"])

    def test_one_time_open_link(self):
        self.srv.nonce = "abc123"
        opener = urllib.request.build_opener(urllib.request.HTTPRedirectHandler())
        self.assertEqual(self.call("/open/wrong", token=False)[0], 403)
        self.srv.nonce = "abc123"            # a wrong guess burns the link
        with opener.open(self.base + "/open/abc123", timeout=5) as r:
            self.assertIn("X-Token", r.read().decode())      # landed on the editor page
        self.assertEqual(self.call("/open/abc123", token=False)[0], 403)   # works once
        self.assertEqual(self.call("/open/", token=False)[0], 403)

    def test_save_load_preview_icon(self):
        cfg = {"settings": {"brightness": 40}, "pages": {"main": {"keys": {"3": {
            "label": "Hi", "command": "true", "bogus": "dropped"}}}}}
        self.assertEqual(self.call("/api/config", json.dumps(cfg).encode())[0], 200)
        with open(self.cfg, "rb") as f:
            on_disk = tomllib.load(f)
        self.assertEqual(on_disk["pages"]["main"]["keys"]["3"], {"label": "Hi", "command": "true"})
        code, body = self.call("/api/config")
        self.assertEqual(json.loads(body)["config"]["settings"]["brightness"], 40)
        code, png = self.call("/api/preview", json.dumps({"key": {"label": "Hi"}}).encode())
        self.assertEqual((code, Image.open(io.BytesIO(png)).size), (200, (85, 85)))
        buf = io.BytesIO()
        Image.new("RGB", (600, 300), "red").save(buf, "PNG")
        code, body = self.call("/api/icon?name=../../evil%20name.png", buf.getvalue())
        path = os.path.expanduser(json.loads(body)["path"])
        self.assertEqual(os.path.dirname(path), os.path.join(self.tmp.name, "icons"))
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(self.call("/api/icon?name=x", b"not an image")[0], 400)
        code, body = self.call("/api/icons")
        self.assertEqual(len(json.loads(body)["builtin"]), len(icons.ICONS))
        self.assertEqual(self.call("/api/icons", token=False)[0], 403)
        self.assertEqual(self.call("/api/appicon?id=no-such.desktop", b"")[0], 200)
        self.assertEqual(json.loads(self.call("/api/glyphs?family=")[1]), {"chars": [], "found": False})
        self.assertEqual(self.call("/api/config", b"[1,2]")[0], 400)


class Backup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def png(self, name, colour):
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Image.new("RGB", (20, 20), colour).save(path)
        return path

    def source(self):
        a, b = self.png("pics/a.png", "red"), self.png("other/a.png", "blue")
        cfg = os.path.join(self.dir, "src", "config.toml")
        config.save_config(cfg, {"settings": {"brightness": 33, "dim_after": 5}, "pages": [
            ["main", {"keys": {"0": {"icon": a, "label": "A", "command": "true"},
                               "1": {"icon": b}, "2": {"icon": a},
                               "3": {"icon": "builtin:play"}, "4": {"icon": "glyph:x"},
                               "5": {"icon": "/nowhere/gone.png", "label": "G"}},
                      "strip": {"0": {"icon": b, "live": "date"}}}],
            ["2", {"keys": {"7": {"label": "x", "double": {"page": "main"}}}}]]})
        return cfg

    def members(self, data):
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            return {m.name: tar.extractfile(m).read() for m in tar}

    def pack(self, files, **kw):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                for k, v in kw.get(name, {}).items():
                    setattr(info, k, v)
                tar.addfile(info, io.BytesIO(data) if info.isfile() else None)
        return out.getvalue()

    def test_round_trip(self):
        src = self.source()
        data, info = backup.export_config(src)
        self.assertEqual(info, {"icons": 2, "missing": ["/nowhere/gone.png"]})
        got = self.members(data)
        names = sorted(n for n in got if n.startswith("icons/"))
        self.assertEqual(len(names), 2)
        self.assertEqual(names[1], "icons/a.png")
        self.assertRegex(names[0], r"^icons/a-[0-9a-f]{8}\.png$")
        packed = tomllib.loads(got["config.toml"].decode())
        self.assertEqual(packed["pages"]["main"]["keys"]["0"]["icon"],
                         packed["pages"]["main"]["keys"]["2"]["icon"])
        self.assertNotIn(self.dir, got["config.toml"].decode())     # no path of this computer
        manifest = json.loads(got[backup.MANIFEST])
        self.assertEqual((manifest["format"], ["icons/" + n for n in manifest["icons"]]), (1, names))

        dst = os.path.join(self.dir, "dst", "config.toml")
        os.makedirs(os.path.dirname(dst))
        with open(dst, "w") as f:
            f.write('[pages.old.keys.0]\nlabel = "old"\n')
        done = backup.import_config(dst, data)
        self.assertEqual((done["icons"], done["dropped"]), (2, []))
        self.assertRegex(done["kept"], r"/dst/config\.toml\.before-import-\d{8}-\d{6}$")
        with open(done["kept"]) as f:
            self.assertIn("old", f.read())
        new, old = config.load_config(dst), config.load_config(src)
        self.assertEqual(list(new["pages"]), ["main", "2"])
        self.assertEqual(new["settings"], old["settings"])
        keys, was = new["pages"]["main"]["keys"], old["pages"]["main"]["keys"]
        icon_dir = os.path.join(self.dir, "dst", "icons")
        for k in ("0", "1", "2"):
            path = os.path.expanduser(keys[k]["icon"])
            self.assertEqual(os.path.dirname(path), icon_dir)
            self.assertEqual(Image.open(path).convert("RGB").getpixel((5, 5)),
                             Image.open(was[k]["icon"]).convert("RGB").getpixel((5, 5)))
        self.assertEqual(keys["0"]["icon"], keys["2"]["icon"])
        self.assertNotEqual(keys["0"]["icon"], keys["1"]["icon"])
        self.assertEqual(keys["5"], was["5"])               # a path that was not packed stays
        self.assertEqual({k: v for k, v in keys["0"].items() if k != "icon"},
                         {"label": "A", "command": "true"})
        self.assertEqual(new["pages"]["2"], old["pages"]["2"])
        # there and back again: the same files, names do not grow
        again = backup.import_config(dst, backup.export_config(dst)[0])
        self.assertEqual(again["config"], new)
        self.assertEqual(len(os.listdir(icon_dir)), 2)

    def test_bad_archives(self):
        dst = os.path.join(self.dir, "config.toml")
        with open(dst, "w") as f:
            f.write('[pages.keep.keys.0]\nlabel = "keep"\n')
        toml = b'[pages.p.keys.0]\nicon = "icons/x.png"\nlabel = "L"\n'
        ok = b'{"format": 1}'
        pax = tarfile.TarInfo("x")
        pax.type, pax.size = tarfile.XHDTYPE, 3 * 1024 ** 3     # claims 3 GB of header
        bomb = io.BytesIO()
        with tarfile.open(fileobj=bomb, mode="w:gz") as tar:
            tar.fileobj.write(pax.tobuf(tarfile.USTAR_FORMAT))
            for _ in range(300):
                tar.fileobj.write(bytes(1024 * 1024))
        bad = {
            "claims a huge header": bomb.getvalue(),
            "much that is not wanted": self.pack({backup.MANIFEST: ok, "config.toml": toml, **{
                f"junk{i}": bytes(7 * 1024 * 1024) for i in range(11)}}),
            "no manifest": self.pack({"config.toml": toml}),
            "another program's": self.pack({backup.MANIFEST: b'{"name": "x"}', "config.toml": toml}),
            "no pages": self.pack({backup.MANIFEST: ok, "config.toml": b"x = 1\n"}),
            "pages of another kind": self.pack({backup.MANIFEST: ok, "config.toml": b"pages = 1\n"}),
            "no archive": b"hello",
            "cut off": backup.export_config(dst)[0][:40],
            "no config": self.pack({backup.MANIFEST: ok, "icons/x.png": b"1"}),
            "bad toml": self.pack({backup.MANIFEST: ok, "config.toml": b"[pages"}),
            "newer": self.pack({backup.MANIFEST: b'{"format": 2}', "config.toml": toml}),
            "huge": self.pack({backup.MANIFEST: ok, "config.toml": toml,
                               "icons/x.png": b"0" * (backup.MAX_FILE + 1)}),
            "config is a link": self.pack({backup.MANIFEST: ok, "config.toml": b""},
                                          **{"config.toml": {"type": tarfile.SYMTYPE,
                                                             "linkname": "/etc/passwd"}}),
        }
        for what, data in bad.items():
            with self.assertRaises(backup.BackupError, msg=what):
                backup.import_config(dst, data)
        self.assertEqual(list(config.load_config(dst)["pages"]), ["keep"])
        self.assertEqual(os.listdir(self.dir), ["config.toml"])     # nothing was written

    def test_only_what_belongs_is_taken(self):
        dst = os.path.join(self.dir, "c", "config.toml")
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), "green").save(buf, "PNG")
        toml = (b'[pages.p.keys.0]\nicon = "icons/ok.png"\n[pages.p.keys.1]\nicon = "icons/text.png"\n'
                b'[pages.p.keys.2]\nicon = "icons/absent.png"\nlabel = "still here"\n'
                b'[pages.p.keys.3]\nicon = "icons/../../evil.png"\n'
                b'[pages.p.keys.4]\nicon = "~/pictures/mine.png"\n'
                b'[pages.p.keys.5]\nicon = "icons/own.png"\n')     # a path of the user's, not packed
        listed = ["ok.png", "text.png", "absent.png", "../../evil.png", 7]
        data = self.pack({backup.MANIFEST: json.dumps({"format": 1, "icons": listed}).encode(),
                          "./config.toml": toml, "icons/ok.png": buf.getvalue(),
                          "icons/text.png": b"not a picture", "../evil.png": buf.getvalue(),
                          "icons/../../evil.png": buf.getvalue(), "/abs.png": buf.getvalue(),
                          "icons/sub/deep.png": buf.getvalue(), "readme.txt": b"hi"})
        done = backup.import_config(dst, data)
        self.assertEqual(done["icons"], 1)
        self.assertEqual(sorted(done["dropped"]), ["../../evil.png", "absent.png", "text.png"])
        self.assertEqual(done["kept"], "")
        keys = done["config"]["pages"]["p"]["keys"]
        self.assertEqual(keys["2"], {"label": "still here"})
        self.assertNotIn("3", keys)
        self.assertEqual(keys["4"], {"icon": "~/pictures/mine.png"})
        self.assertEqual(keys["5"], {"icon": "icons/own.png"})
        found = sorted(os.path.relpath(os.path.join(d, f), self.dir)
                       for d, _, fs in os.walk(self.dir) for f in fs)
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0], "c/config.toml")
        self.assertRegex(found[1], r"^c/icons/ok-[0-9a-f]{8}\.png$")

    def test_export_takes_pictures_only(self):
        secret = os.path.join(self.dir, "id_rsa")
        with open(secret, "w") as f:
            f.write("PRIVATE KEY")
        os.mkfifo(os.path.join(self.dir, "pipe"))
        big = self.png("big.png", "red")
        Image.new("RGB", (900, 600), "teal").save(big)
        jpg = os.path.join(self.dir, "photo.jpg")
        Image.new("RGB", (300, 300), "navy").save(jpg)
        cfg = os.path.join(self.dir, "c", "config.toml")
        paths = [secret, os.path.join(self.dir, "pipe"), "/dev/zero", self.dir, "relative/x.png",
                 big, jpg]
        config.save_config(cfg, {"pages": [["p", {"keys": {
            str(i): {"icon": p} for i, p in enumerate(paths)}}]]})
        data, info = backup.export_config(cfg)
        self.assertEqual((info["icons"], info["missing"]), (2, paths[:5]))
        got = self.members(data)
        self.assertEqual(sorted(n for n in got if n.startswith("icons/")),
                         ["icons/big.png", "icons/photo.png"])
        self.assertNotIn(b"PRIVATE", b"".join(got.values()))
        with Image.open(io.BytesIO(got["icons/big.png"])) as img:
            self.assertEqual((img.format, max(img.size)), ("PNG", 256))
        with self.assertRaises(OSError):                 # nothing saved yet: nothing to export
            backup.export_config(os.path.join(self.dir, "none.toml"))

    def test_disk_trouble_stops_the_import(self):
        src = self.source()
        data = backup.export_config(src)[0]
        dst = os.path.join(self.dir, "d", "config.toml")
        config.save_config(dst, {"pages": [["keep", {}]]})
        with open(os.path.join(self.dir, "d", "icons"), "w") as f:      # a file in the way
            f.write("x")
        with self.assertRaises(OSError):
            backup.import_config(dst, data)
        self.assertEqual(list(config.load_config(dst)["pages"]), ["keep"])

    def test_editor_and_command_line(self):
        src = self.source()
        srv = gui.make_server(src)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def call(path, data=None, token=True):
            req = urllib.request.Request(base + path, data=data)
            if token:
                req.add_header("X-Token", srv.token)
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, r.read(), r.headers
            except urllib.error.HTTPError as e:
                return e.code, e.read(), e.headers
        self.assertEqual(call("/api/export", token=False)[0], 403)
        code, data, headers = call("/api/export")
        self.assertEqual((code, headers["X-Icons"], headers["X-Missing"]), (200, "2", "1"))
        self.assertRegex(headers["Content-Disposition"],
                         r'^attachment; filename="streamdock-backup-\d{4}-\d\d-\d\d\.tar\.gz"$')
        self.assertIn("config.toml", self.members(data))
        self.assertEqual(call("/api/import", data, token=False)[0], 403)
        self.assertEqual(call(f"/api/import?t={srv.token}", data, token=False)[0], 403)
        code, body, _ = call("/api/import", b"junk")
        self.assertEqual(code, 400)
        self.assertIn("not a Stream Dock export", json.loads(body)["error"])
        config.save_config(src, {"pages": [["gone", {}]]})
        code, body, _ = call("/api/import", data)
        answer = json.loads(body)
        self.assertEqual((code, [p[0] for p in answer["config"]["pages"]], answer["icons"]),
                         (200, ["main", "2"], 2))
        self.assertEqual(os.path.dirname(os.path.expanduser(
            answer["config"]["pages"][0][1]["keys"]["0"]["icon"])), srv.icon_dir)

        from streamdock import __main__ as cli
        out = os.path.join(self.dir, "out.tar.gz")
        other = os.path.join(self.dir, "cli", "config.toml")
        with mock.patch("sys.stdout", io.StringIO()) as said, mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(cli.main(["export", out, "-c", src]), 0)
            self.assertEqual(os.stat(out).st_mode & 0o777, 0o600)
            self.assertEqual(cli.main(["export", out + "2", "-c", out + ".none"]), 1)
            self.assertEqual(cli.main(["import", out, "-c", other]), 0)
            self.assertIn("imported 2 page(s) and 2 picture(s)", said.getvalue())
            self.assertEqual(cli.main(["import", src, "-c", other]), 1)     # not an archive
        self.assertEqual(list(config.load_config(other)["pages"]), ["main", "2"])


if __name__ == "__main__":
    unittest.main()
