"""streamdockctl - command line tool and daemon for the Mirabox Stream Dock 293S."""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time

from . import __version__
from .config import DEFAULT_CONFIG
from .device import (KEY_COUNT, KEY_SIZE, SLOT_COUNT, STRIP_SIZE, StreamDock,
                     StreamDockError, find_devices)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="streamdockctl", description=__doc__)
    ap.add_argument("--version", action="version", version=f"streamdockctl {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info", help="show device and firmware")
    g = sub.add_parser("gui", help="open the key editor in your browser")
    g.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    g.add_argument("-p", "--port", type=int, default=0)
    g.add_argument("--no-browser", action="store_true")
    g.add_argument("--exit-when-closed", action="store_true",
                   help="quit when the editor page is closed (used by the menu launcher)")
    r = sub.add_parser("run", help="run the daemon")
    r.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    x = sub.add_parser("export", help="write the config and its key pictures to a .tar.gz")
    x.add_argument("file", nargs="?", help="default: streamdock-backup-<date>.tar.gz here")
    x.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    y = sub.add_parser("import", help="replace the config by one from an export")
    y.add_argument("file")
    y.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    b = sub.add_parser("brightness", help="set brightness 0-100")
    b.add_argument("percent", type=int)
    sub.add_parser("clear", help="blank all keys")
    sub.add_parser("sleep", help="screen off")
    sub.add_parser("wake", help="screen on")
    i = sub.add_parser("image", help="show an image file on a slot (0-17)")
    i.add_argument("slot", type=int, choices=range(SLOT_COUNT), metavar="SLOT")
    i.add_argument("file")
    t = sub.add_parser("text", help="show text on a slot (0-17)")
    t.add_argument("slot", type=int, choices=range(SLOT_COUNT), metavar="SLOT")
    t.add_argument("text")
    t.add_argument("--bg", default="#000000")
    t.add_argument("--fg", default="#ffffff")
    sub.add_parser("test", help="draw the slot number on every slot")
    m = sub.add_parser("monitor", help="print key events (and raw reports with -r)")
    m.add_argument("-r", "--raw", action="store_true")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "run":
            from .daemon import Daemon
            Daemon(args.config).run()
            return 0
        if args.cmd == "gui":
            from .gui import serve
            serve(args.config, args.port, not args.no_browser, args.exit_when_closed)
            return 0
        if args.cmd == "export":
            from . import backup
            data, info = backup.export_config(args.config)
            path = args.file or backup.default_name()
            # like the config itself: commands in it may contain secrets
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            print(f"wrote {path}: the config and {info['icons']} picture(s)")
            for icon in info["missing"]:
                print(f"not included, no picture that can be read: {icon}", file=sys.stderr)
            return 0
        if args.cmd == "import":
            from . import backup
            with open(args.file, "rb") as f:
                data = f.read(backup.MAX_TOTAL + 1)
            if len(data) > backup.MAX_TOTAL:
                raise ValueError("the archive is too large")
            done = backup.import_config(args.config, data)
            print(f"imported {len(done['config']['pages'])} page(s) and {done['icons']} picture(s)")
            if done["kept"]:
                print(f"the config it replaced is kept as {done['kept']}")
            for icon in done["dropped"]:
                print(f"picture left out, not in the archive or not a picture: {icon}",
                      file=sys.stderr)
            return 0
        image = None
        if args.cmd == "image":
            from PIL import Image
            image = Image.open(args.file)
            image.load()
        if args.cmd == "info":
            devs = find_devices()
            if not devs:
                print("no Stream Dock found")
                return 1
            for path in devs:
                d = StreamDock(path)
                print(f"{path}: Mirabox Stream Dock 293S, firmware {d.firmware_version()}, "
                      f"{KEY_COUNT} keys + {SLOT_COUNT - KEY_COUNT} display slots")
                d.close(blank=False)
            return 0
        d = StreamDock()
        try:
            if args.cmd == "brightness":
                d.set_brightness(args.percent)
            elif args.cmd == "clear":
                d.clear()
                d.refresh()
            elif args.cmd == "sleep":
                d.sleep()
            elif args.cmd == "wake":
                d.wake()
            elif args.cmd == "image":
                d.wake()
                d.set_image(args.slot, image)
            elif args.cmd == "text":
                from .render import render_tile
                size = KEY_SIZE if args.slot < KEY_COUNT else STRIP_SIZE
                d.wake()
                d.set_image(args.slot, render_tile(size, args.text.replace("\\n", "\n"),
                                                   bg=args.bg, fg=args.fg))
            elif args.cmd == "test":
                from .render import render_tile
                d.wake()
                d.set_brightness(60)
                for s in range(SLOT_COUNT):
                    size = KEY_SIZE if s < KEY_COUNT else STRIP_SIZE
                    d.set_image(s, render_tile(size, str(s), bg="#14143c" if s < KEY_COUNT
                                               else "#3c1414"), refresh=False)
                d.refresh()
            elif args.cmd == "monitor":
                def stamp() -> str:  # milliseconds, so hold times can be read off
                    t = time.time()
                    return time.strftime("%H:%M:%S", time.localtime(t)) + f".{int(t * 1000) % 1000:03d}"
                d.on_key = lambda slot, down: print(
                    f"{stamp()} key {slot} {'down' if down else 'up'}", flush=True)
                if args.raw:
                    d.raw_hook = lambda data: print(
                        f"{stamp()}   raw {data[:16].hex()}", flush=True)
                gone = threading.Event()
                d.on_disconnect = gone.set
                d.start(passive=True)
                print("press keys on the dock, Ctrl+C to stop", flush=True)
                try:
                    gone.wait()
                    print("device disconnected", file=sys.stderr)
                    return 1
                except KeyboardInterrupt:
                    pass
        finally:
            d.close(blank=False)
        return 0
    except (StreamDockError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
