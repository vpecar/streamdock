"""Local web UI for editing the Stream Dock config (streamdockctl gui)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from PIL import Image

from . import __version__, apps, backup, icons, players, stats, status
from .config import clean_slot, clip_label, load_config, save_config
from .device import KEY_SIZE, STRIP_COUNT, STRIP_SIZE
from .render import load_icon, render_song, render_tile

MAX_BODY = 8 * 1024 * 1024


def save_icon(icon_dir: str, name: str, data: bytes) -> str:
    img = load_icon(io.BytesIO(data))
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", os.path.splitext(os.path.basename(name))[0])
    stem = (stem.strip("_") or "icon")[:40]
    digest = hashlib.sha1(data).hexdigest()[:8]
    os.makedirs(icon_dir, exist_ok=True)
    path = os.path.join(icon_dir, f"{stem}-{digest}.png")
    img.save(path, "PNG")
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path.startswith(home + os.sep) else path


def _data_url(img) -> str:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def builtin_icons() -> list[dict]:
    out = []
    for name in icons.ICONS:
        mask = icons.glyph(name, 40)
        img = Image.new("RGBA", mask.size, (255, 255, 255, 0))
        img.putalpha(mask)
        out.append({"name": name, "png": _data_url(img)})
    return out


def current_song(srv, kind: str) -> dict:
    """The song to preview with: the one playing or paused, else an example."""
    try:
        song = players.now_playing()
    except players.PlayerError:
        song = None
    if song:
        art = None
        if kind in ("cover", "cover-song"):
            with srv.art_lock:          # requests at the same moment share one download
                stamp = players.art_stamp(song["art_url"])
                if srv.art[0] != stamp or srv.art[1] is None:
                    srv.art = (stamp, players.load_art(song["art_url"]))
                art = srv.art[1]
        return {**song, "art": art}
    art = Image.new("RGBA", (128, 128), "#3b5b8c")
    note = icons.glyph("music", 96)
    art.paste(Image.new("RGB", note.size, "white"), (16, 16), note)
    return {"title": "Song title", "artist": "Artist", "album": "Album", "art": art}


def app_list(srv) -> list[dict]:
    """Installed applications with thumbnails; scanned once per editor session."""
    with srv.apps_lock:
        if srv.apps is None:
            srv.apps = {}
            for app in apps.list_apps():
                thumb = None
                if app["icon_path"]:
                    try:
                        img = load_icon(app["icon_path"])
                        img.thumbnail((40, 40))
                        thumb = _data_url(img)
                    except Exception:
                        app["icon_path"] = None
                srv.apps[app["id"]] = {**app, "thumb": thumb}
        return [{"id": a["id"], "name": a["name"], "command": a["command"],
                 "thumb": a["thumb"]} for a in srv.apps.values()]


# ---- HTTP -----------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "streamdock-gui"

    def log_message(self, *a):
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode())

    def _authorised(self, url) -> bool:
        # Host check defeats DNS rebinding; the token defeats other local pages.
        srv = self.server
        if self.headers.get("Host", "") not in srv.hosts:
            return False
        token = self.headers.get("X-Token") or parse_qs(url.query).get("t", [""])[0]
        if not hmac.compare_digest(token.encode(), srv.token.encode()):
            return False
        srv.last_seen, srv.bye_at = time.monotonic(), 0.0
        return True

    def _body(self, most: int = MAX_BODY) -> bytes:
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if not 0 <= n <= most:
            raise ValueError("bad request size")
        return self.rfile.read(n)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path.startswith("/open/") and self.headers.get("Host", "") in self.server.hosts:
            with self.server.apps_lock:          # single use
                nonce, self.server.nonce = self.server.nonce, ""
            if nonce and hmac.compare_digest(url.path[6:].encode(), nonce.encode()):
                self.send_response(303)
                self.send_header("Location", f"/?t={self.server.token}")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if not self._authorised(url):
            return self._send(403, b"forbidden - open the link printed by streamdockctl gui",
                              "text/plain")
        if url.path == "/":
            html = (self.server.html.replace("__TOKEN__", self.server.token)
                    .replace("__LOGO__", self.server.logo)
                    .replace("__VERSION__", __version__))
            return self._send(200, html.encode(), "text/html; charset=utf-8")
        if url.path == "/api/icons":
            return self._json({
                "builtin": builtin_icons(), "fonts": icons.symbol_fonts(),
                "stats": [{"id": stats.PREFIX + n, "name": desc, "interval": every}
                          for n, (_, desc, every) in stats.STATS.items()]})
        if url.path == "/api/glyphs":
            family = parse_qs(url.query).get("family", [""])[0][:100]
            chars = icons.font_chars(family) if family else []
            return self._json({"chars": chars, "found": bool(chars)})
        if url.path == "/api/apps":
            try:
                return self._json({"apps": app_list(self.server)})
            except Exception as e:
                return self._json({"error": f"cannot list applications: {e}"}, 500)
        if url.path == "/api/players":
            try:
                app_list(self.server)
            except Exception:           # still show what is running
                pass
            try:
                running = players.list_players()
            except players.PlayerError:
                running = []
            return self._json({"players": players.overview(
                running, list((self.server.apps or {}).values()))})
        if url.path == "/api/device":
            return self._json(status.check())
        if url.path == "/api/log":
            return self._json({"log": status.report()})
        if url.path == "/api/export":
            try:
                data, info = backup.export_config(self.server.config_path)
            except Exception as e:
                return self._json({"error": f"cannot export: {e}"}, 500)
            self.send_response(200)
            self.send_header("Content-Type", "application/gzip")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'attachment; filename="{backup.default_name()}"')
            self.send_header("X-Icons", str(info["icons"]))
            self.send_header("X-Missing", str(len(info["missing"])))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
            return
        if url.path == "/api/config":
            try:
                return self._json({"config": _wire(load_config(self.server.config_path)),
                                   "path": self.server.config_path})
            except Exception as e:
                return self._json({"error": f"cannot read config: {e}"}, 500)
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        url = urlparse(self.path)
        if not self._authorised(url) or not self.headers.get("X-Token"):
            return self._send(403, b"forbidden", "text/plain")
        try:
            body = self._body(backup.MAX_TOTAL if url.path == "/api/import" else MAX_BODY)
            if url.path == "/api/import":
                done = backup.import_config(self.server.config_path, body, self.server.icon_dir)
                return self._json({**done, "config": _wire(done["config"])})
            if url.path == "/api/ping":
                return self._json({"ok": True})
            if url.path == "/api/bye":      # the page is closing (or reloading)
                self.server.bye_at = time.monotonic()
                return self._json({"ok": True})
            if url.path == "/api/config":
                clean = save_config(self.server.config_path, json.loads(body))
                return self._json({"config": _wire(clean)})
            if url.path == "/api/preview":
                req = json.loads(body)
                slot = clean_slot(req.get("key"))
                st = req.get("settings") if isinstance(req.get("settings"), dict) else {}
                if slot.get("app") and not slot.get("icon"):
                    app_list(self.server)
                icon, label = apps.decorate(slot, lambda i: (self.server.apps or {}).get(i))
                if stats.is_stat(slot.get("live")):   # show the real value
                    song = stats.is_song(slot["live"])
                    label = clip_label(stats.read(slot["live"], slot.get("label", "")),
                                       *((12, 120) if song else ()))
                elif "live" in slot and not label:
                    label = "live"
                size = STRIP_SIZE if req.get("strip") else KEY_SIZE
                look = dict(
                    bg=slot.get("bg") or str(st.get("bg") or "#000000"),
                    fg=slot.get("fg") or str(st.get("fg") or "#ffffff"),
                    font=slot.get("font") or str(st.get("font") or ""))
                if req.get("playing") and slot.get("playing"):   # its look while music plays
                    tiles = render_song(slot["playing"], current_song(self.server, slot["playing"]), size, STRIP_COUNT, **look)
                    img = Image.new("RGBA", (size, len(tiles) * (size + 8) - 8))
                    for i, t in enumerate(tiles):
                        img.paste(t, (0, i * (size + 8)))
                else:
                    img = render_tile(size, label=label, icon=icon, wrap=stats.is_song(slot.get("live")),
                                      font_size=slot.get("font_size", 0), **look)
                buf = io.BytesIO()
                img.save(buf, "PNG")
                return self._send(200, buf.getvalue(), "image/png")
            if url.path == "/api/appicon":   # copy an application's icon next to the config
                app_id = parse_qs(url.query).get("id", [""])[0]
                app_list(self.server)
                app = self.server.apps.get(app_id)
                if not app or not app["icon_path"]:
                    return self._json({"path": ""})
                with open(app["icon_path"], "rb") as f:
                    data = f.read(MAX_BODY)
                return self._json({"path": save_icon(self.server.icon_dir, app_id, data)})
            if url.path == "/api/icon":
                name = parse_qs(url.query).get("name", ["icon"])[0]
                return self._json({"path": save_icon(self.server.icon_dir, name, body)})
        except Exception as e:  # report to the page instead of dropping the socket
            return self._json({"error": str(e) or type(e).__name__}, 400)
        self._send(404, b"not found", "text/plain")


def _wire(cfg: dict) -> dict:
    """Pages as an ordered list: JS objects would reorder numeric page names."""
    return {"settings": cfg["settings"], "pages": [[k, v] for k, v in cfg["pages"].items()]}


def _open_browser(srv) -> None:
    """Open the editor without putting the token on a command line other users can read.

    The browser gets a link that works once; the server swaps it for the real one.
    """
    srv.nonce = secrets.token_urlsafe(24)
    webbrowser.open(f"http://127.0.0.1:{srv.server_address[1]}/open/{srv.nonce}")


def make_server(config_path: str, port: int = 0) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    srv.token = secrets.token_urlsafe(24)
    srv.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    srv.last_seen, srv.bye_at = time.monotonic(), 0.0
    srv.apps, srv.apps_lock = None, threading.Lock()
    srv.nonce = ""
    srv.art, srv.art_lock = (None, None), threading.Lock()     # last cover previewed
    srv.config_path = os.path.abspath(os.path.expanduser(config_path))
    srv.icon_dir = os.path.join(os.path.dirname(srv.config_path), "icons")
    with open(os.path.join(os.path.dirname(__file__), "gui.html"), encoding="utf-8") as f:
        srv.html = f.read()
    try:
        with open(os.path.join(os.path.dirname(__file__), "logo.png"), "rb") as f:
            srv.logo = "data:image/png;base64," + base64.b64encode(f.read()).decode()
    except OSError:
        srv.logo = ""
    return srv


def _watch(srv, idle: float = 180.0, grace: float = 4.0) -> None:
    """Stop the server once the page has closed or has been silent for a while."""
    while True:
        time.sleep(1)
        now = time.monotonic()
        if (srv.bye_at and now - srv.bye_at > grace) or now - srv.last_seen > idle:
            srv.shutdown()
            return


def serve(config_path: str, port: int = 0, open_browser: bool = True,
          exit_when_closed: bool = False) -> None:
    srv = make_server(config_path, port)
    port = srv.server_address[1]
    url = f"http://127.0.0.1:{port}/?t={srv.token}"
    print(f"Stream Dock editor: {url}\nediting {srv.config_path} - Ctrl+C to quit",
          flush=True)
    if open_browser:
        _open_browser(srv)
    if exit_when_closed:
        threading.Thread(target=_watch, args=(srv,), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
