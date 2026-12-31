"""Config file handling shared by the daemon and the editor: validation and TOML output."""
from __future__ import annotations

import json
import os
import re
import shutil
import tomllib

from . import players
from .device import KEY_COUNT, STRIP_COUNT

DEFAULT_CONFIG = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "streamdock", "config.toml")

STR_FIELDS = ("label", "icon", "bg", "fg", "font", "live", "app", "keys", "media", "text",
              "page", "brightness")
ACTION_FIELDS = ("app", "command", "keys", "media", "text", "page", "brightness")
GESTURES = ("double", "shifted")    # sub-tables with the actions of a double tap / shift + tap
# what a tile shows while music plays; the WIDE ones fill all three display slots and
# belong to the first one, elsewhere they become their one-tile version
PLAYING = ("cover", "song", "title", "artist", "album", "cover-song", "song-wide")
WIDE = {"cover-song": "cover", "song-wide": "song"}
BANNERS = ("top", "middle", "bottom")     # rows that can announce a new song
SETTING_STR = ("default_page", "bg", "fg", "font", "strip_side")
_BARE = re.compile(r"^[A-Za-z0-9_-]+$")
_BRIGHT = re.compile(r"^[+-]?\d{1,3}$")


def clip_label(text: str, lines: int = 5, width: int = 40) -> str:
    """Bound label size so rendering stays fast whatever a command prints."""
    return "\n".join(l[:width] for l in str(text).strip("\n").split("\n")[:lines])


# ---- config <-> TOML ------------------------------------------------------
def _text(v) -> str:
    """str() without NUL bytes or lone surrogates (neither survives a round trip)."""
    return str(v).replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")


def _s(v: str) -> str:
    return json.dumps(v, ensure_ascii=False).replace("\x7f", "\\u007f")


def _key(k: str) -> str:
    return k if _BARE.match(k) else _s(k)


def _value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(_value(x) for x in v) + "]"
    return _s(str(v))


def to_toml(cfg: dict) -> str:
    out = ["# Stream Dock config - edited by `streamdockctl gui`.",
           "# See config.example.toml for a description of every option.", "",
           "[settings]"]
    out += [f"{_key(k)} = {_value(v)}" for k, v in cfg.get("settings", {}).items()]
    for name, page in cfg.get("pages", {}).items():
        wrote = False
        for kind in ("keys", "strip"):
            for idx in sorted(page.get(kind, {}), key=int):
                slot = page[kind][idx]
                head = f"pages.{_key(name)}.{kind}.{idx}"
                out += ["", f"[{head}]"]
                out += [f"{_key(k)} = {_value(v)}" for k, v in slot.items()
                        if not isinstance(v, dict)]
                for sub, table in slot.items():   # [pages.x.keys.3.double] after the key
                    if isinstance(table, dict):
                        out += ["", f"[{head}.{_key(sub)}]"]
                        out += [f"{_key(k)} = {_value(v)}" for k, v in table.items()]
                wrote = True
        if not wrote:
            out += ["", f"[pages.{_key(name)}]"]
    return "\n".join(out) + "\n"


def _num(v, lo, hi, integer=False):
    try:
        n = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    if n != n or n in (float("inf"), float("-inf")):
        return None
    n = max(lo, min(hi, n))
    return int(n) if integer or n == int(n) else n


def clean_actions(raw) -> dict:
    """The action fields of a double tap / shift + tap table."""
    c = clean_slot(raw, gestures=False)
    return {k: v for k, v in c.items() if k in ACTION_FIELDS}


def clean_slot(raw, gestures: bool = True) -> dict:
    """Keep only known, non-empty, correctly typed fields of one key."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for f in STR_FIELDS:
        v = raw.get(f)
        if isinstance(v, (str, int)) and not isinstance(v, bool):
            v = _text(v)
            if v.strip():
                out[f] = v if f in ("label", "text") else v.strip()
    if "brightness" in out and not _BRIGHT.match(out["brightness"]):
        del out["brightness"]
    if "media" in out and not players.valid(out["media"]):
        del out["media"]
    if "label" in out:
        out["label"] = clip_label(out["label"])
    cmd = raw.get("command")
    if isinstance(cmd, str) and _text(cmd).strip():
        out["command"] = _text(cmd).strip()
    elif isinstance(cmd, list):
        cmds = [_text(c).strip() for c in cmd if isinstance(c, str) and _text(c).strip()]
        if cmds:
            out["command"] = cmds[0] if len(cmds) == 1 else cmds
    if (n := _num(raw.get("font_size"), 0, 80, integer=True)):
        out["font_size"] = n
    if "live" in out and (n := _num(raw.get("interval"), 1, 86400)) is not None:
        out["interval"] = n
    if raw.get("playing") in PLAYING:
        out["playing"] = raw["playing"]
    if gestures:
        if raw.get("shift") is True:
            # the shift key does nothing else when pressed
            out = {k: v for k, v in out.items() if k not in ACTION_FIELDS}
            out["shift"] = True
        else:
            for g in GESTURES:
                if (acts := clean_actions(raw.get(g))):
                    out[g] = acts
    return out


def clean_config(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("config must be an object")
    settings = {}
    rs = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
    if (n := _num(rs.get("brightness"), 0, 100, integer=True)) is not None:
        settings["brightness"] = n
    for f in SETTING_STR:
        if isinstance(rs.get(f), str) and _text(rs[f]).strip():
            settings[f] = _text(rs[f]).strip()
    if not isinstance(rs.get("double_tap_ms"), bool) and (
            n := _num(rs.get("double_tap_ms"), 100, 1000, integer=True)) is not None:
        settings["double_tap_ms"] = n
    if not isinstance(rs.get("dim_after"), bool) and (
            n := _num(rs.get("dim_after"), 0, 1440)):       # minutes; 0 or absent: never
        settings["dim_after"] = max(0.1, round(n, 2))
    if not isinstance(rs.get("dim_brightness"), bool) and (
            n := _num(rs.get("dim_brightness"), 0, 100, integer=True)) is not None:
        settings["dim_brightness"] = n
    if isinstance(rs.get("ignore_messengers"), bool):
        settings["ignore_messengers"] = rs["ignore_messengers"]
    if rs.get("song_banner") in BANNERS:
        settings["song_banner"] = rs["song_banner"]
    pages = {}
    rp = raw.get("pages")
    if isinstance(rp, list):  # the editor sends [[name, page], ...] to keep the order
        rp = {p[0]: p[1] for p in rp if isinstance(p, list) and len(p) == 2
              and isinstance(p[0], str)}
    if not isinstance(rp, dict):
        rp = {}
    for name, page in rp.items():
        name = _text(name).strip()
        if not name or len(name) > 40 or not isinstance(page, dict):
            continue
        entry = {}
        for kind, count in (("keys", KEY_COUNT), ("strip", STRIP_COUNT)):
            slots = {}
            src = page.get(kind) if isinstance(page.get(kind), dict) else {}
            for idx, slot in src.items():
                if str(idx).isdigit() and int(idx) < count:
                    c = clean_slot(slot)
                    if kind == "strip":
                        c = {k: v for k, v in c.items() if k in (
                            "label", "icon", "bg", "fg", "font", "font_size",
                            "live", "interval", "playing")}
                    if (kind == "keys" or int(idx) != 0) and c.get("playing") in WIDE:
                        c["playing"] = WIDE[c["playing"]]
                    if c:
                        slots[str(int(idx))] = c
            if slots:
                entry[kind] = slots
        pages[name] = entry
    if not pages:
        pages["main"] = {}
    if settings.get("default_page") not in pages:
        settings["default_page"] = next(iter(pages))
    return {"settings": settings, "pages": pages}


def example_path() -> str | None:
    """The starter config shipped with the program, wherever it is installed."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(os.path.dirname(here), "config.example.toml"),
                 "/usr/share/streamdock/config.example.toml"):
        if os.path.isfile(path):
            return path
    return None


def ensure_config(path: str) -> bool:
    """Create a starter config if there is none yet. True if one was created."""
    if os.path.lexists(path):
        return False
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    src, text = example_path(), "[pages.main]\n"
    if src:
        with open(src, encoding="utf-8") as f:
            text = f.read()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return True


def load_config(path: str, missing_ok: bool = True) -> dict:
    """Read and normalise the config. Raises OSError / TOMLDecodeError / ValueError."""
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError:
        if not missing_ok:
            raise
        raw = {}
    return clean_config(raw)


def save_config(path: str, cfg) -> dict:
    """Normalise cfg, write it atomically and return what was written."""
    clean = clean_config(cfg)
    data = to_toml(clean).encode("utf-8")
    tomllib.loads(data.decode("utf-8"))  # never write something the daemon cannot read
    path = os.path.realpath(path)        # write through a symlinked config
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = 0o600                         # commands may contain secrets
    if os.path.exists(path):
        mode = os.stat(path).st_mode & 0o777
        if not os.path.exists(path + ".bak"):
            shutil.copy2(path, path + ".bak")  # keep the hand-written original once
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return clean
