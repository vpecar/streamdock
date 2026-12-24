"""Installed desktop applications (name, command, icon) for the editor's app picker."""
from __future__ import annotations

import configparser
import glob
import os
import re
import shutil

_HOME = os.path.expanduser("~")
_DATA_DIRS = [os.path.join(_HOME, ".local/share"), "/usr/local/share", "/usr/share",
              os.path.join(_HOME, ".local/share/flatpak/exports/share"),
              "/var/lib/flatpak/exports/share", "/var/lib/snapd/desktop"]
_SIZES = ("96", "128", "256", "64", "72", "48", "512", "32")


def _icon_roots() -> list[str]:
    roots = []
    for base in [os.path.join(_HOME, ".icons")] + [os.path.join(d, "icons") for d in _DATA_DIRS]:
        try:
            themes = sorted(os.listdir(base))
        except OSError:
            continue
        # hicolor is where applications install their own icons: look there first
        themes.sort(key=lambda t: (t != "hicolor", t.startswith("HighContrast")))
        roots += [os.path.join(base, t) for t in themes]
    return roots


def find_icon(name: str, roots: list[str]) -> str | None:
    """Path of a PNG for a desktop-entry Icon= value, or None."""
    if not name:
        return None
    if os.path.isabs(name):
        return name if name.lower().endswith(".png") and os.path.isfile(name) else None
    if "/" in name or name.startswith("."):
        return None
    name = name.removesuffix(".png")
    for root in roots:
        for size in _SIZES:
            for sub in (f"{size}x{size}/apps", f"apps/{size}", f"{size}/apps"):
                path = os.path.join(root, sub, name + ".png")
                if os.path.isfile(path):
                    return path
    for d in _DATA_DIRS:
        path = os.path.join(d, "pixmaps", name + ".png")
        if os.path.isfile(path):
            return path
    return None


_FIELD_CODES = "fFuUdDnNickvm"


def _command(exec_line: str) -> str:
    """Exec= value as a shell command: field codes (%f, %U, ...) removed, %% -> %."""
    out = exec_line.replace("\\\\", "\\")       # desktop-entry string escaping
    out = re.sub(r"%(.)", lambda m: "%" if m.group(1) == "%" else
                 "" if m.group(1) in _FIELD_CODES else m.group(0), out)
    return re.sub(r"\s+", " ", out).strip()


def _shown_here(entry) -> bool:
    """OnlyShowIn / NotShowIn against the current desktop (no filtering if unknown)."""
    desktops = {d for d in os.environ.get("XDG_CURRENT_DESKTOP", "").split(":") if d}
    if not desktops:
        return True
    only = {d for d in entry.get("OnlyShowIn", "").split(";") if d}
    never = {d for d in entry.get("NotShowIn", "").split(";") if d}
    return (not only or bool(only & desktops)) and not (never & desktops)


def _media_kind(entry) -> str:
    """"player" for media players, "browser" for web browsers, else ""."""
    cats = set(entry.get("Categories", "").split(";"))
    if "Settings" in cats or entry.get("Name", "").strip().endswith("Settings"):
        return ""
    if "Player" in cats and cats & {"AudioVideo", "Audio", "Video"}:
        return "player"
    return "browser" if "WebBrowser" in cats else ""


def list_apps() -> list[dict]:
    """[{id, name, command, media, icon_path}] sorted by name; user entries override system ones."""
    roots = _icon_roots()
    apps: dict[str, dict] = {}
    for d in reversed(_DATA_DIRS):          # later (user) directories win
        for path in sorted(glob.glob(os.path.join(d, "applications", "**", "*.desktop"),
                                     recursive=True)):
            cp = configparser.RawConfigParser(interpolation=None, strict=False)
            cp.optionxform = str
            try:
                cp.read(path, encoding="utf-8")
                e = cp["Desktop Entry"]
            except (configparser.Error, KeyError, OSError, UnicodeDecodeError):
                continue
            app_id = os.path.basename(path)
            hidden = (e.get("NoDisplay", "").lower() == "true"
                      or e.get("Hidden", "").lower() == "true")
            if e.get("TryExec") and not shutil.which(e["TryExec"]):
                hidden = True
            if (e.get("Type") != "Application" or hidden or not e.get("Exec")
                    or not e.get("Name") or not _shown_here(e)):
                apps.pop(app_id, None)
                continue
            cmd = _command(e["Exec"])
            if not cmd:
                continue
            if e.get("Terminal", "").lower() == "true":
                cmd = "x-terminal-emulator -e " + cmd
            apps[app_id] = {"id": app_id, "name": e["Name"].strip()[:60], "command": cmd,
                            "media": _media_kind(e),
                            "icon_path": find_icon(e.get("Icon", "").strip(), roots)}
    return sorted(apps.values(), key=lambda a: (a["name"].lower(), a["id"]))


def decorate(slot: dict, lookup) -> tuple[str, str]:
    """(icon, label) to draw for a key: its own, else those of the application it opens.

    lookup(app_id) returns an entry of list_apps() or None.
    """
    icon, label = slot.get("icon", ""), slot.get("label", "")
    if not icon and slot.get("app"):
        app = lookup(slot["app"])
        if app and app.get("icon_path"):
            icon = app["icon_path"]
        elif not label:
            label = app["name"] if app else slot["app"].removesuffix(".desktop")
    return icon, label
