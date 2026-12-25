"""How the dock is doing: written by the daemon, read by the editor.

The daemon keeps a small JSON file in the runtime folder (gone after a reboot). The
editor combines it with what it can see itself, so it can also tell when the daemon is
not there to write anything.
"""
from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import time

from . import __version__
from .device import find_devices

UNIT = "streamdock.service"
RULE = "60-streamdock.rules"
RULE_DIRS = ("/etc/udev/rules.d", "/run/udev/rules.d", "/usr/lib/udev/rules.d", "/lib/udev/rules.d")
LOG_LINES = 300


def status_path() -> str:
    """Path of the status file, "" when there is no runtime folder to keep it in."""
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(base, "streamdock-status.json") if os.path.isdir(base) else ""


# ---- the daemon's side -----------------------------------------------------
def write(path: str, state: str, **extra) -> None:
    """Raises OSError when it cannot be written."""
    tmp = f"{path}.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "version": __version__, "state": state, **extra}, f)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def remove(path: str) -> None:
    """Remove the file, unless another daemon has taken it over."""
    try:
        with open(path, encoding="utf-8") as f:
            if json.load(f).get("pid") == os.getpid():
                os.unlink(path)
    except (OSError, ValueError, AttributeError):
        pass


# ---- the editor's side -----------------------------------------------------
def read(path: str) -> dict | None:
    """What the running daemon reported, None if there is none (a killed one leaves its file)."""
    try:
        with open(path, encoding="utf-8") as f:
            found = json.load(f)
        with open(f"/proc/{int(found['pid'])}/cmdline", "rb") as f:
            return found if b"streamdock" in f.read() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _output(*cmd: str) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=10,
                              stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def service_state() -> str:
    """systemd's ActiveState of our unit, "missing" if not installed, "" if it cannot tell."""
    out = _output("systemctl", "--user", "show", "-p", "LoadState", "-p", "ActiveState", UNIT)
    found = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if found.get("LoadState") == "not-found":
        return "missing"
    return found.get("ActiveState", "")


def _answer(state: str, level: str, text: str, hint: str = "", command: str = "", **extra) -> dict:
    return {"state": state, "level": level, "text": text, "hint": hint, "command": command, **extra}


def check() -> dict:
    """State of the dock for the editor: level is "ok", "wait" or "err"."""
    path = status_path()
    daemon = read(path) if path else None
    if not daemon:
        service = service_state()
        if service in ("active", "reloading"):
            return _answer("silent", "wait", "Status unknown",
                           "The service is running but does not report its status. Restart it:",
                           f"systemctl --user restart {UNIT}")
        if service in ("activating", "failed"):
            return _answer("failing", "err", "Service fails to start",
                           "The background service stops right after starting. The log shows why.")
        if service == "missing":
            return _answer("missing", "err", "Service not installed",
                           "The background service is not installed, so keys do nothing. "
                           "Install the package again, or run install.sh from a checkout.")
        return _answer("stopped", "err", "Service not running",
                       "The background service is not running, so keys do nothing. "
                       "Start it, now and at every login:",
                       f"systemctl --user enable --now {UNIT}")
    if daemon.get("state") == "connected":
        return _answer("connected", "ok", "Connected", firmware=str(daemon.get("firmware") or ""))
    devices = find_devices()
    if not devices:
        return _answer("waiting", "wait", "No dock found",
                       "Plug the dock in; it is picked up within a few seconds.")
    if not any(os.access(d, os.R_OK | os.W_OK) for d in devices):
        if any(os.path.exists(os.path.join(d, RULE)) for d in RULE_DIRS):
            return _answer("permission", "err", "No permission",
                           "The dock is plugged in but may not be opened yet. "
                           "Unplug it and plug it in again, or run:",
                           "sudo udevadm control --reload && "
                           "sudo udevadm trigger --subsystem-match=hidraw --action=add")
        return _answer("permission", "err", "No permission",
                       f"The dock is plugged in but may not be opened: the udev rule {RULE} is "
                       "missing. Install the package again, or copy the rule from the project to "
                       "/etc/udev/rules.d, then plug the dock in again.")
    if daemon.get("error"):
        return _answer("error", "err", "Cannot open the dock", str(daemon["error"]))
    return _answer("connecting", "wait", "Connecting…")


def _journal_line(raw: str) -> str:
    entry = json.loads(raw)
    msg = entry.get("MESSAGE")
    if isinstance(msg, list):       # bytes, when it is not plain text
        msg = bytes(msg).decode("utf-8", "replace")
    at = time.localtime(int(entry["__REALTIME_TIMESTAMP"]) / 1e6)
    # the daemon's own lines start with the time already
    msg = re.sub(r"^\d\d:\d\d:\d\d ", "", str(msg or ""))
    if msg.startswith("xdotool failed: Command "):      # up to 0.5.1 this held the typed text
        msg = "xdotool failed"
    return time.strftime("%Y-%m-%d %H:%M:%S ", at) + msg


def _private(text: str) -> str:
    """Leave out the home folder, which holds the user's name."""
    home = os.path.expanduser("~").rstrip("/")
    if not home:
        return text
    names = {home, os.path.realpath(home)}
    names |= {n[4:] for n in names if n.startswith("/var/home/")}   # Fedora Atomic links /home there
    pattern = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.sub(rf"(?:{pattern})(?![\w-]|\.\w)", "~", text)


def report() -> str:
    """The recent log under a few facts about the system, to read or to paste in a bug report.

    Made to be posted: no host name and no home folder path, unlike plain journalctl output.
    """
    now = check()
    try:
        distro = platform.freedesktop_os_release().get("PRETTY_NAME", "")
    except OSError:
        distro = ""
    head = [f"StreamDock {__version__}, Python {platform.python_version()}",
            f"System: {distro or 'unknown'}, Linux {platform.release()}",
            f"Desktop: {os.environ.get('XDG_CURRENT_DESKTOP') or 'unknown'}, "
            f"{os.environ.get('XDG_SESSION_TYPE') or 'unknown session'}",
            f"Dock: {now['text']}" + (f", firmware {now['firmware']}" if now.get("firmware") else "")
            + (f" ({now['hint']})" if now["state"] == "error" else "")]
    lines = []
    for raw in _output("journalctl", "--user", "-u", UNIT, "-n", str(LOG_LINES), "--no-pager",
                       "-q", "-o", "json").splitlines():
        try:
            lines.append(_journal_line(raw))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    if not lines:
        lines = ["No log found. The service may never have run, or this system keeps no journal "
                 "for users. Running 'streamdockctl run' in a terminal shows the messages there."]
    return _private("\n".join(head + [""] + lines))
