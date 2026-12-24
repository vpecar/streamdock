"""Control media players directly over D-Bus (MPRIS), using systemd's busctl.

A media key goes to whichever player the desktop picks, which can be a messenger
that registers as a player but cannot play anything. Here we choose ourselves.
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlparse
from urllib.request import urlopen

from .render import load_icon

# action -> (MPRIS method, media key for players without MPRIS)
ACTIONS = {
    "play-pause": ("PlayPause", "XF86AudioPlay"),
    "next": ("Next", "XF86AudioNext"),
    "previous": ("Previous", "XF86AudioPrev"),
    "stop": ("Stop", "XF86AudioStop"),
}
PREFIX = "org.mpris.MediaPlayer2."
_PATH = "/org/mpris/MediaPlayer2"
_ROOT = "org.mpris.MediaPlayer2"
_PLAYER = "org.mpris.MediaPlayer2.Player"
_BUS = ("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus")
_PROPS = "org.freedesktop.DBus.Properties"
_RANK = {"Playing": 0, "Paused": 1}

# matched against whole words of the player's name, bus name and process name ...
_MESSENGERS = {"signal", "slack", "discord", "vesktop", "webcord", "skype", "skypeforlinux",
               "teams", "zoom", "element", "tdesktop", "wire", "threema", "ferdium",
               "rambox", "franz", "mattermost", "zapzap", "caprine"}
# ... and these also against the start of a word ("ViberPC", "TelegramDesktop")
_MESSENGER_STARTS = ("viber", "telegram", "whatsapp")


class PlayerError(Exception):
    pass


def split(value: str) -> tuple[str, str]:
    """"next@Audacious" -> ("next", "Audacious"); no player means automatic."""
    action, _, player = value.partition("@")
    return action, player


def valid(value: str) -> bool:
    action, player = split(value)
    return action in ACTIONS and len(player) <= 80 and ("@" not in value or bool(player.strip()))


def is_messenger(*names: str) -> bool:
    words = [w for n in names for w in re.split(r"[^a-z0-9]+", n.lower()) if w]
    return any(w in _MESSENGERS or w.startswith(_MESSENGER_STARTS) for w in words)


def _call(env, dest: str, path: str, iface: str, method: str, *args: str):
    """Call a D-Bus method and return the list of values it answered with."""
    try:
        r = subprocess.run(
            ["busctl", "--user", "--json=short", "--timeout=2", "--auto-start=no", "call", "--",
             dest, path, iface, method, *args],
            capture_output=True, text=True, errors="replace", timeout=4, env=env,
            stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise PlayerError(f"cannot use busctl: {e}") from e
    if r.returncode:
        raise PlayerError(r.stderr.strip() or f"{method} failed")
    try:
        return json.loads(r.stdout)["data"] if r.stdout.strip() else []
    except (ValueError, KeyError, TypeError) as e:
        raise PlayerError(f"unexpected answer to {method}") from e


def _props(env, bus: str, iface: str) -> dict:
    data = _call(env, bus, _PATH, _PROPS, "GetAll", "s", iface)
    return {k: v.get("data") for k, v in data[0].items()}


_identity: dict = {}    # bus name -> what _describe found out that does not change


def _describe(env, bus: str) -> dict | None:
    try:
        state = _props(env, bus, _PLAYER)
    except (PlayerError, LookupError, AttributeError):
        return None                     # just quit, or does not answer
    fixed = _identity.get(bus)
    if fixed is None:
        fixed = _identify(env, bus)
        if len(_identity) > 200:
            _identity.clear()
        _identity[bus] = fixed
    return {**fixed, "state": state, "status": str(state.get("PlaybackStatus") or "")}


def _identify(env, bus: str) -> dict:
    short = re.sub(r"\.instance[^.]*$", "", bus[len(PREFIX):])
    root, process = {}, ""
    try:
        root = _props(env, bus, _ROOT)
    except (PlayerError, LookupError, AttributeError):
        pass
    try:                                # some messengers only call themselves "chromium"
        pid = int(_call(env, *_BUS, "GetConnectionUnixProcessID", "s", bus)[0])
        with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as f:
            process = f.read().strip()
    except (PlayerError, LookupError, TypeError, ValueError, OSError):
        pass
    name = str(root.get("Identity") or "").strip()[:80] or short
    desktop = str(root.get("DesktopEntry") or "")
    return {"bus": bus, "short": short, "name": name, "desktop": desktop,
            "messenger": is_messenger(name, short, process, desktop)}


def list_players(env=None) -> list[dict]:
    """Running players. Raises PlayerError when the session bus cannot be asked."""
    try:
        names = _call(env, *_BUS, "ListNames")[0]
    except LookupError as e:
        raise PlayerError("unexpected answer to ListNames") from e
    # playerctld only mirrors another player
    buses = sorted(n for n in names if n.startswith(PREFIX) and n != PREFIX + "playerctld")
    if not buses:
        return []
    with ThreadPoolExecutor(min(8, len(buses))) as pool:     # one stuck player costs one timeout
        return [p for p in pool.map(lambda b: _describe(env, b), buses) if p]


def _can(p: dict, action: str) -> bool:
    s = p["state"]
    if s.get("CanControl") is False:
        return False
    if action == "play-pause":
        return bool(s.get("CanPause") if p["status"] == "Playing" else s.get("CanPlay"))
    if action == "stop":
        return p["status"] in ("Playing", "Paused")
    return bool(s.get("CanGoNext" if action == "next" else "CanGoPrevious"))


def _ids(desktop: str) -> set[str]:
    d = desktop.lower().removesuffix(".desktop")
    out = {d, d.rpartition(".")[2]}              # org.videolan.VLC is also "vlc"
    if d.startswith("google-chrome"):
        out.add("chrome")
    return out - {"", "browser", "player", "desktop", "app"}    # says nothing: com.brave.Browser


def names_of(player: dict) -> set[str]:
    """Every name, in lower case, a running player answers to."""
    names = {player["name"].lower()} | _ids(player["desktop"])
    if player["short"].lower() != "chromium":    # shared by every program built on Chromium
        names.add(player["short"].lower())
    return names


def aliases(target: str, installed=()) -> set[str]:
    """The names to look for: a program's menu name can differ from its player name."""
    out = {target.lower()}
    for app in installed:
        if app["name"].lower() == target.lower():
            out |= _ids(app["id"])
    return out


def overview(running: list[dict], installed) -> list[dict]:
    """What the editor offers: installed players and browsers, then anything else running."""
    out, seen = [], set()
    for app in installed:
        if not app["media"] or app["name"] in seen:
            continue
        seen.add(app["name"])
        want = aliases(app["name"], installed)
        mine = [p for p in running if want & names_of(p)]
        out.append({"name": app["name"], "kind": app["media"], "running": bool(mine),
                    "messenger": False, "aliases": sorted(want.union(*map(names_of, mine)))})
    known = {a for o in out for a in o["aliases"]}
    for p in running:
        if p["name"] not in seen and (p["messenger"] or not names_of(p) & known):
            seen.add(p["name"])
            out.append({"name": p["name"], "kind": "other", "running": True,
                        "messenger": p["messenger"], "aliases": sorted(names_of(p))})
    return out


def choose(players: list[dict], action: str, target: str = "", last: str = "",
           ignore_messengers: bool = True, installed=()) -> dict | None:
    """The player an action goes to: the named one, else the one playing, else the one
    used last, else a paused one, else any that can do it."""
    if target:
        want = aliases(target, installed)
        found = [p for p in players if want & names_of(p)]
    else:
        found = [p for p in players if _can(p, action)
                 and not (ignore_messengers and p["messenger"])]
    # several players can share a name: the first two terms sort those out
    return min(found, default=None, key=lambda p: (
        ignore_messengers and p["messenger"], not _can(p, action),
        p["status"] != "Playing", p["bus"] != last, _RANK.get(p["status"], 2)))


# ---- what is playing ------------------------------------------------------
_song_lock = threading.Lock()
_song_cache: tuple[float, list] = (-10.0, [])
_last_playing = ""      # so that a paused song stays when several players are paused


def _meta(p: dict, key: str) -> str:
    meta = p["state"].get("Metadata")
    v = meta.get(key) if isinstance(meta, dict) else None
    v = v.get("data") if isinstance(v, dict) else None
    if isinstance(v, list):
        v = ", ".join(str(x) for x in v if x)
    return " ".join(str(v or "").split())


def _title(p: dict) -> str:
    title = _meta(p, "xesam:title")
    if not title:       # untagged file: its name without the extension
        name = unquote(urlparse(_meta(p, "xesam:url")).path).rpartition("/")[2]
        title = name.rpartition(".")[0] or name
    return title


def now_playing(target: str = "", paused: bool = True) -> dict | None:
    """{title, artist, album, art_url} of the song that is playing (or paused), else None.

    Messengers are skipped unless target names one. Raises PlayerError.
    """
    global _song_cache, _last_playing
    with _song_lock:        # keys showing the song at the same moment share one look
        at, running = _song_cache
        if time.monotonic() - at > 1.0:
            running = list_players()
            _song_cache = (time.monotonic(), running)
        want = aliases(target) if target else set()
        found = [p for p in running if _title(p)
                 and (p["status"] == "Playing" or paused and p["status"] == "Paused")
                 and (want & names_of(p) if target else not p["messenger"])]
        p = min(found, default=None, key=lambda p: (_RANK[p["status"]], p["bus"] != _last_playing))
        if p is None:
            return None
        if p["status"] == "Playing" and not target:
            _last_playing = p["bus"]
    return {"title": _title(p)[:200], "artist": _meta(p, "xesam:artist")[:200],
            "album": _meta(p, "xesam:album")[:200],
            "art_url": _meta(p, "mpris:artUrl")}


_ART_MAX = 10 * 1024 * 1024


def art_stamp(url: str) -> tuple:
    """Changes when the cover does: some players reuse one file for every song."""
    try:
        st = os.stat(unquote(urlparse(url).path)) if url.startswith("file:") else None
        return (url, st.st_mtime_ns, st.st_size) if st else (url,)
    except (OSError, ValueError):
        return (url,)


def load_art(url: str):
    """The cover as an image, or None. Players give a local file or (Spotify) a web address."""
    try:
        if url.startswith("file:"):
            with open(unquote(urlparse(url).path), "rb") as f:
                data = f.read(_ART_MAX)
        elif url.startswith("https:"):
            with urlopen(url, timeout=5) as r:
                data = r.read(_ART_MAX)
        else:
            return None
        return load_icon(io.BytesIO(data))
    except Exception:       # gone already, no network, not an image
        return None


def send(player: dict, action: str, env=None) -> None:
    _call(env, player["bus"], _PATH, _PLAYER, ACTIONS[action][0])
