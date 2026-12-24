"""Built-in live values: `live = "stat:cpu"` and friends, read from /proc and /sys.

They need no shell and no extra tools. A value is shown under a short title
("CPU" over "23%"); a label set on the key replaces that title.
"""
from __future__ import annotations

import glob
import math
import os
import re
import threading
import time

from . import players

PREFIX = "stat:"

# name -> (title, description, suggested refresh in seconds); the editor lists these
STATS = {
    "cpu": ("CPU", "CPU usage", 2),
    "ram": ("RAM", "Memory in use (%)", 5),
    "ram-used": ("RAM", "Memory in use (size)", 5),
    "ram-free": ("Free", "Memory available (size)", 5),
    "swap": ("Swap", "Swap in use (%)", 10),
    "disk": ("Disk", "Disk space used (%)", 60),
    "disk-used": ("Disk", "Disk space used (size)", 60),
    "disk-free": ("Free", "Disk space free (size)", 60),
    "temp": ("Temp", "CPU temperature", 5),
    "load": ("Load", "Load average (1 min)", 5),
    "net-down": ("Down", "Download speed", 2),
    "net-up": ("Up", "Upload speed", 2),
    "uptime": ("Up", "Time since boot", 60),
    "battery": ("Bat", "Battery charge", 60),
    "song": ("", "Song playing (artist and title)", 3),
    "song-title": ("", "Song playing (title)", 3),
    "song-artist": ("", "Song playing (artist)", 3),
    "song-album": ("", "Song playing (album)", 3),
}

_CPU_SENSORS = ("coretemp", "k10temp", "zenpower", "cpu_thermal", "soc_thermal",
                "x86_pkg_temp", "acpitz")
_WINDOW = 0.25      # seconds measured when there is no recent earlier sample
_STALE = 10.0       # an earlier sample older than this is not used (see read())
_DISK_TIMEOUT = 5.0  # a dead network mount must not hang a key for ever

_lock = threading.Lock()
_samples: dict = {}     # key -> (monotonic time, counters, result given for them)
_stuck: set = set()     # paths whose statvfs call has not come back yet
_local = threading.local()


def is_stat(spec) -> bool:
    return isinstance(spec, str) and spec.strip().lower().startswith(PREFIX)


def is_song(spec) -> bool:
    """Song names can be long: they are wrapped over several lines."""
    return is_stat(spec) and spec.strip()[len(PREFIX):].strip().lower().startswith("song")


def read(spec: str, title: str = "", max_age: float = _STALE) -> str:
    """Text for a `stat:` spec. Never raises: an unknown or unreadable value is "?".

    Rates (CPU, network) are averaged since the previous read when that was at
    most max_age seconds ago - pass a little over the refresh interval.
    """
    _local.max_age = max_age
    name, _, arg = spec.strip()[len(PREFIX):].partition(":")
    name, arg = name.strip().lower(), arg.strip()
    default = STATS.get(name, ("", "", 0))[0]
    if name.startswith("disk") and arg not in ("", "/"):
        default = os.path.basename(os.path.expanduser(arg).rstrip("/")) or default
    try:
        value = _READERS[name](arg)
    except Exception:   # missing sensor, odd /proc contents, unknown name, ...
        value = "?"
    title = title.strip() or default
    return f"{title}\n{value}" if title else value


# ---- helpers --------------------------------------------------------------
def _size(n: float) -> str:
    """Bytes as a short string: 512M, 6.2G, 1.8T."""
    n = max(0.0, float(n))
    for unit in "BKMGTP":
        if n < 999.5 or unit == "P":
            break
        n /= 1024
    return f"{n:.1f}{unit}" if n < 9.95 and unit not in "BK" else f"{n:.0f}{unit}"


def _first_line(path: str) -> str:
    with open(path) as f:
        return f.readline().strip()


def _num_key(path: str):
    """Sort key putting temp2 before temp10 and hwmon2 before hwmon10."""
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", path)]


def _rate(key, sample):
    """(seconds, before, now) for counters returned by sample().

    Uses the previous call's reading when it is recent, so a key refreshed every
    few seconds shows the average since its last refresh; otherwise it measures
    over a short window. Keys showing the same value at the same moment share
    one measurement.
    """
    max_age = getattr(_local, "max_age", _STALE)
    now, cur = time.monotonic(), sample()
    with _lock:
        prev = _samples.get(key)
        age = now - prev[0] if prev else -1.0
        if prev and 0 <= age < 0.2 and prev[2]:
            return prev[2]
        if prev and 0.2 <= age <= max_age:
            result = (age, prev[1], cur)
            _samples[key] = (now, cur, result)
            return result
    time.sleep(_WINDOW)
    later, nxt = time.monotonic(), sample()
    result = (later - now, cur, nxt)
    with _lock:
        _samples[key] = (later, nxt, result)
    return result


# ---- readers --------------------------------------------------------------
def _cpu_times():
    with open("/proc/stat") as f:
        v = [int(x) for x in f.readline().split()[1:9]]
    return sum(v), v[3] + (v[4] if len(v) > 4 else 0)      # total, idle + iowait


def _cpu(arg):
    _, (t0, i0), (t1, i1) = _rate("cpu", _cpu_times)
    total = t1 - t0
    busy = 0.0 if total <= 0 else (total - (i1 - i0)) / total
    return f"{round(100 * max(0.0, min(1.0, busy)))}%"


def _meminfo() -> dict:
    out = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, _, v = line.partition(":")
            out[k] = int(v.split()[0]) * 1024
    if "MemAvailable" not in out:   # kernels before 3.14
        out["MemAvailable"] = out["MemFree"] + out.get("Buffers", 0) + out.get("Cached", 0)
    return out


def _ram(arg):
    m = _meminfo()
    return f"{round(100 * (m['MemTotal'] - m['MemAvailable']) / m['MemTotal'])}%"


def _ram_used(arg):
    m = _meminfo()
    return _size(m["MemTotal"] - m["MemAvailable"])


def _ram_free(arg):
    return _size(_meminfo()["MemAvailable"])


def _swap(arg):
    m = _meminfo()
    total = m.get("SwapTotal", 0)
    return f"{round(100 * (total - m.get('SwapFree', 0)) / total)}%" if total else "0%"


def _statvfs(arg):
    path = os.path.expanduser(arg) if arg else "/"
    with _lock:
        if path in _stuck:      # an earlier call is still waiting for this mount
            raise TimeoutError(path)
        _stuck.add(path)
    box = []

    def work():
        try:
            box.append(os.statvfs(path))
        except OSError as e:
            box.append(e)
        finally:
            with _lock:
                _stuck.discard(path)

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(_DISK_TIMEOUT)
    if not box:
        raise TimeoutError(path)
    if isinstance(box[0], OSError):
        raise box[0]
    return box[0]


def _disk(arg):
    s = _statvfs(arg)
    used = s.f_blocks - s.f_bfree
    usable = used + s.f_bavail      # what df calls 100%: leaves out the root reserve
    return f"{math.ceil(100 * used / usable)}%" if usable else "0%"


def _disk_used(arg):
    s = _statvfs(arg)
    return _size((s.f_blocks - s.f_bfree) * s.f_frsize)


def _disk_free(arg):
    s = _statvfs(arg)
    return _size(s.f_bavail * s.f_frsize)


def _temp_sources():
    """(sensor name, file) pairs for every temperature the kernel exposes."""
    for d in sorted(glob.glob("/sys/class/hwmon/hwmon*"), key=_num_key):
        try:
            name = _first_line(os.path.join(d, "name"))
        except OSError:
            continue
        for f in sorted(glob.glob(os.path.join(d, "temp*_input")), key=_num_key):
            yield name, f
    for d in sorted(glob.glob("/sys/class/thermal/thermal_zone*"), key=_num_key):
        try:
            yield _first_line(os.path.join(d, "type")), os.path.join(d, "temp")
        except OSError:
            continue


def _temp(arg):
    sources = list(_temp_sources())
    if arg:     # stat:temp:nvme picks a sensor by (part of) its name
        wanted = [s for s in sources if arg.lower() in s[0].lower()]
    else:
        wanted = [s for n in _CPU_SENSORS for s in sources if s[0] == n] or sources
    for _, path in wanted:
        try:
            milli = int(_first_line(path))
        except (OSError, ValueError):
            continue
        if -50_000 < milli < 200_000:
            return f"{round(milli / 1000)}°C"
    raise LookupError("no temperature sensor")


def _load(arg):
    return _first_line("/proc/loadavg").split()[0]


def _net_bytes(iface: str):
    rows = {}
    with open("/proc/net/dev") as f:
        for line in f.readlines()[2:]:
            name, _, rest = line.rpartition(":")
            v = rest.split()
            rows[name.strip()] = (int(v[0]), int(v[8]))
    if iface:
        use = [iface] if iface in rows else []
    else:
        # real network cards only: a bridge, VPN or tap carries the same bytes again
        use = [n for n in rows if os.path.exists(f"/sys/class/net/{n}/device")] \
            or [n for n in rows if n != "lo"]
    if not use:
        raise LookupError("no such network interface")
    return sum(rows[n][0] for n in use), sum(rows[n][1] for n in use)


def _net(arg, index):
    dt, before, now = _rate(("net", arg, index), lambda: _net_bytes(arg))
    return _size(max(0, now[index] - before[index]) / dt if dt > 0 else 0) + "/s"


def _uptime(arg):
    minutes = int(float(_first_line("/proc/uptime").split()[0])) // 60
    d, h, m = minutes // 1440, minutes // 60 % 24, minutes % 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


def _battery(arg):
    for d in sorted(glob.glob("/sys/class/power_supply/*")):
        try:
            if arg and arg.lower() not in os.path.basename(d).lower():
                continue
            # without a name, only the computer's own battery (not a mouse's)
            if not arg and (_first_line(os.path.join(d, "type")) != "Battery"
                            or os.path.exists(os.path.join(d, "scope"))
                            and _first_line(os.path.join(d, "scope")) == "Device"):
                continue
            return f"{int(_first_line(os.path.join(d, 'capacity')))}%"
        except (OSError, ValueError):
            continue
    raise LookupError("no battery")


def _song(arg, *fields):
    song = players.now_playing(arg)
    return song and "\n".join(song[f] for f in fields if song[f]) or "\u266a"   # a note: silence


_READERS = {
    "song": lambda a: _song(a, "artist", "title"), "song-title": lambda a: _song(a, "title"),
    "song-artist": lambda a: _song(a, "artist"), "song-album": lambda a: _song(a, "album"),
    "cpu": _cpu, "ram": _ram, "ram-used": _ram_used, "ram-free": _ram_free,
    "swap": _swap, "disk": _disk, "disk-used": _disk_used, "disk-free": _disk_free,
    "temp": _temp, "load": _load, "net-down": lambda a: _net(a, 0),
    "net-up": lambda a: _net(a, 1), "uptime": _uptime, "battery": _battery,
}
