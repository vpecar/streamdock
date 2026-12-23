"""Tests that need no hardware. Run: python3 -m unittest discover -s tests"""
import io
import json
import os
import tempfile
import threading
import time
import tomllib
import unittest
import urllib.error
import urllib.request

from PIL import Image

from streamdock import apps, config, daemon, device, gui, icons, stats
from streamdock.render import render_tile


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
        for slot in (0, 1):
            c = d.slot_cfg("a", slot)
            d._run_live(("a", slot), c["live"], c.get("label", ""))
            d.step()
        self.assertRegex(d.live_text[("a", 0)], r"^Since\n\d+")
        self.assertEqual(d.live_text[("a", 1)], "?")
        self.assertEqual(d.live_busy, set())


class Stats(unittest.TestCase):
    def test_every_stat_reads(self):
        for name, (title, _, every) in stats.STATS.items():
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


if __name__ == "__main__":
    unittest.main()
