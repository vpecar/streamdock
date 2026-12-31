"""Export the config with the pictures its keys use as one .tar.gz, and import it again.

In the archive:
    streamdock-backup.json   {"format": 1, "version": "...", "icons": ["<file>", ...]}
    config.toml              the config; a key's picture is named "icons/<file>" in it
    icons/<file>             those pictures, as the small PNGs the dock is given anyway

On import the pictures go into the icons folder beside the config, as the editor's
uploads do, and the config is checked like any other before it replaces the present one.
"""
from __future__ import annotations

import copy
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import stat
import tarfile
import time
import tomllib

from PIL import Image

from . import __version__
from .config import clean_config, load_config, save_config, to_toml
from .render import load_icon

FORMAT = 1
MANIFEST = "streamdock-backup.json"
PREFIX = "icons/"
KEPT = ".before-import"         # added to the config's name, with the time, for the copy kept
MAX_FILE = 8 * 1024 * 1024      # one picture, or the config
MAX_TOTAL = 64 * 1024 * 1024    # all of an archive, unpacked
MAX_MEMBERS = 2000
_NOT_FILES = ("builtin:", "glyph:")
_DIGEST = re.compile(r"-[0-9a-f]{8}(?=\.[^.]*$|$)")     # what an upload or import adds to a name


class BackupError(ValueError):
    pass


def _slots(cfg: dict):
    for page in cfg.get("pages", {}).values():
        for kind in ("keys", "strip"):
            yield from page.get(kind, {}).values()


def _is_file(icon) -> bool:
    return isinstance(icon, str) and bool(icon) and not icon.startswith(_NOT_FILES)


def _picture(data: bytes) -> bytes:
    """The picture as a PNG of at most 256 pixels; raises for what is no picture, or a huge one.

    One that is such a PNG already is kept byte for byte, so exporting and importing again
    and again always gives the same files.
    """
    with Image.open(io.BytesIO(data)) as probe:
        small = probe.format == "PNG" and max(probe.size) <= 256
    img = load_icon(io.BytesIO(data))
    if small:
        return data
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def _read_file(path: str) -> bytes:
    """A regular file of at most MAX_FILE bytes; OSError for anything else."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)     # a pipe must not make us wait
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a file")
        data = f.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise OSError("too large")
    return data


def _add(tar: tarfile.TarFile, name: str, data: bytes, mtime: float) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mtime, info.mode = len(data), int(mtime), 0o644
    tar.addfile(info, io.BytesIO(data))


def export_config(config_path: str) -> tuple[bytes, dict]:
    """(the archive, {"icons": packed, "missing": [pictures that could not be read]}).

    Raises OSError when there is no config to export, BackupError when it is too much.
    """
    cfg = copy.deepcopy(load_config(config_path, missing_ok=False))
    packed: dict[str, str] = {}         # path as written in the config -> name in the archive
    files: dict[str, bytes] = {}        # name in the archive -> content
    missing = []
    for slot in _slots(cfg):
        icon = slot.get("icon")
        if not _is_file(icon):
            continue
        if icon not in packed:
            path = os.path.expanduser(icon)     # as the dock opens it
            try:
                # only pictures: a config from elsewhere must not make this pack other files
                data = _picture(_read_file(path))
            except Exception:
                missing.append(icon)
                packed[icon] = ""
            else:
                stem = os.path.splitext(os.path.basename(path))[0] or "icon"
                name = stem + ".png"
                if files.get(name, data) != data:       # another picture of the same name
                    name = f"{stem}-{hashlib.sha1(data).hexdigest()[:8]}.png"
                files[name] = data
                packed[icon] = PREFIX + name
        if packed[icon]:
            slot["icon"] = packed[icon]
        # one that cannot be read stays as it is written: it may exist where this is imported
    if sum(map(len, files.values())) > MAX_TOTAL - MAX_FILE:
        raise BackupError("the pictures are too large to export together")
    now = time.time()
    manifest = {"format": FORMAT, "version": __version__, "icons": sorted(files)}
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        _add(tar, MANIFEST, json.dumps(manifest).encode(), now)
        _add(tar, "config.toml", to_toml(cfg).encode("utf-8"), now)
        for name, data in files.items():
            _add(tar, PREFIX + name, data, now)
    return out.getvalue(), {"icons": len(files), "missing": missing}


class _Capped(io.RawIOBase):
    """The unpacked archive, up to a limit: whatever its headers claim, no more is inflated."""

    def __init__(self, data: bytes, limit: int):
        self.src = gzip.GzipFile(fileobj=io.BytesIO(data))
        self.left = limit

    def readable(self) -> bool:
        return True

    def readinto(self, buf) -> int:
        chunk = self.src.read(len(buf))
        self.left -= len(chunk)
        if self.left < 0:
            raise BackupError("the archive is too large")
        buf[:len(chunk)] = chunk
        return len(chunk)


def _read(data: bytes) -> tuple[dict, dict[str, bytes], set[str]]:
    """(config as written in the archive, its pictures, the names the export listed).

    Nothing is unpacked to disk.
    """
    raw, files, manifest = None, {}, None
    try:
        stream = io.BufferedReader(_Capped(data, MAX_TOTAL + MAX_MEMBERS * 1536))
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for count, m in enumerate(tar):
                if count >= MAX_MEMBERS:
                    raise BackupError("too many files in the archive")
                name = m.name.removeprefix("./")
                wanted = name in (MANIFEST, "config.toml") or (
                    name.startswith(PREFIX) and "/" not in name[len(PREFIX):]
                    and name[len(PREFIX):] not in ("", ".", ".."))
                if not m.isfile() or not wanted:
                    continue
                if m.size > MAX_FILE:
                    raise BackupError("the archive is too large")
                content = tar.extractfile(m).read()
                if name == MANIFEST:
                    manifest = content
                elif name == "config.toml":
                    raw = content
                else:
                    files[name] = content
    except BackupError:
        raise
    except (tarfile.TarError, EOFError, OSError, ValueError) as e:
        raise BackupError(f"not a Stream Dock export ({e})") from None
    if raw is None or manifest is None:
        raise BackupError("not a Stream Dock export")
    try:
        manifest = json.loads(manifest)
        fmt, listed = manifest.get("format"), manifest.get("icons", [])
    except (ValueError, AttributeError):
        fmt, listed = None, []
    if not isinstance(fmt, int) or isinstance(fmt, bool) or fmt < 1 or not isinstance(listed, list):
        raise BackupError("not a Stream Dock export")
    if fmt > FORMAT:
        raise BackupError("this export was made by a newer version of Stream Dock")
    try:
        cfg = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise BackupError(f"the config in the archive cannot be read: {e}") from None
    if not isinstance(cfg.get("pages"), dict) or not cfg["pages"]:
        raise BackupError("not a Stream Dock export (its config has no pages)")
    return cfg, files, {PREFIX + n for n in listed if isinstance(n, str)}


def _icon_path(icon_dir: str, name: str, data: bytes) -> str:
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", os.path.splitext(_DIGEST.sub("", name))[0])
    stem = (stem.strip("_") or "icon")[:40]
    return os.path.join(icon_dir, f"{stem}-{hashlib.sha1(data).hexdigest()[:8]}.png")


def import_config(config_path: str, data: bytes, icon_dir: str | None = None) -> dict:
    """Replace the config by the one in the archive.

    Returns {"config": as written, "icons": pictures stored, "dropped": [pictures that were
    not in the archive or are no pictures], "kept": copy of the config replaced, or ""}.
    Raises BackupError (a ValueError) or OSError; the present config is then untouched.
    """
    raw, files, listed = _read(data)
    cfg = clean_config(raw)
    config_path = os.path.abspath(os.path.expanduser(config_path))
    icon_dir = icon_dir or os.path.join(os.path.dirname(config_path), "icons")
    home = os.path.expanduser("~")
    pictures: dict[str, bytes] = {}     # where to store -> what
    stored: dict[str, str] = {}         # name in the config -> path to write there instead
    dropped = []
    for slot in _slots(cfg):
        icon = slot.get("icon")
        if not _is_file(icon) or icon not in listed:
            continue                    # built in, a symbol, or a path left as it was written
        if icon not in stored:
            stored[icon] = ""
            try:
                png = _picture(files[icon])
            except Exception:           # not there, or whatever Pillow makes of a non-picture
                dropped.append(icon[len(PREFIX):])
            else:
                path = _icon_path(icon_dir, icon[len(PREFIX):], png)
                pictures[path] = png
                stored[icon] = "~" + path[len(home):] if path.startswith(home + os.sep) else path
        if stored[icon]:
            slot["icon"] = stored[icon]
        else:
            del slot["icon"]
    # from here on a failure is the disk's, and must stop the import: OSError goes up
    if pictures:
        os.makedirs(icon_dir, exist_ok=True)
    for path, png in pictures.items():
        if not os.path.exists(path):
            with open(path + ".tmp", "wb") as f:
                f.write(png)
            os.replace(path + ".tmp", path)
    kept = ""
    real = os.path.realpath(config_path)
    if os.path.isfile(real):
        kept = real + KEPT + time.strftime("-%Y%m%d-%H%M%S")
        shutil.copy2(real, kept)
    clean = save_config(config_path, cfg)
    return {"config": clean, "icons": len(pictures), "dropped": dropped, "kept": kept}


def default_name() -> str:
    return time.strftime("streamdock-backup-%Y-%m-%d.tar.gz")
