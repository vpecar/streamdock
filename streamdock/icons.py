"""Built-in icon set, drawn with Pillow so it needs no image files.

Each icon is a list of drawing steps on a 24x24 grid:
  L x y x y ...   polyline, 2 units wide, round caps
  P x y x y ...   filled polygon
  C cx cy r       circle outline          D cx cy r   filled disc
  X cx cy r       erase a disc            E x0 y0 x1 y1  ellipse outline
  A cx cy r a b   arc from angle a to b (degrees, clockwise from 3 o'clock)
  R x0 y0 x1 y1 r rounded rectangle outline   F ... the same, filled
Use in a config as  icon = "builtin:<name>".

Any character of an installed font can also be an icon (see the end of this file):
  icon = "glyph:<character>"  or  icon = "glyph:<character>@<font family>"
"""
from __future__ import annotations

import functools
import os
import re
import subprocess
import time

from PIL import Image, ImageDraw, ImageFont

PREFIX = "builtin:"
_SPEAKER = "P 3 9 7 9 12 4 12 20 7 15 3 15"
_MIC = "R 9 2 15 14 3; A 12 11 7 0 180; L 12 18 12 22; L 8 22 16 22"

ICONS: dict[str, str] = {
    # media
    "play": "P 7 4 20 12 7 20",
    "pause": "F 6 4 10 20 1; F 14 4 18 20 1",
    "play-pause": "P 2 5 12 12 2 19; F 14 5 17 19 1; F 19 5 22 19 1",
    "stop": "F 5 5 19 19 2",
    "next": "P 5 5 14 12 5 19; F 16 5 19 19 1",
    "previous": "P 19 5 10 12 19 19; F 5 5 8 19 1",
    "record": "D 12 12 7",
    "music": "L 9 18 9 5 20 3 20 16; D 6.5 18 2.8; D 17.5 16 2.8",
    "volume-up": _SPEAKER + "; A 12 12 5 -45 45; A 12 12 9 -45 45",
    "volume-down": _SPEAKER + "; A 12 12 5 -45 45",
    "mute": _SPEAKER + "; L 16 9 22 15; L 22 9 16 15",
    "mic": _MIC,
    "mic-off": _MIC + "; L 3 3 21 21",
    "video": "R 2 6 16 18 2; P 16 11 22 7 22 17 16 13",
    "camera": "R 2 6 22 20 2; C 12 13 4; L 8 6 9 3 15 3 16 6",
    "image": "R 3 4 21 20 2; D 8 9 1.5; L 4 18 10 12 14 16 17 13 21 17",
    # apps and places
    "terminal": "R 2 4 22 20 2; L 6 9 10 12 6 15; L 12 15 17 15",
    "folder": "L 3 5 10 5 12 8 21 8 21 19 3 19 3 5",
    "file": "L 6 3 14 3 19 8 19 21 6 21 6 3; L 14 3 14 8 19 8",
    "globe": "C 12 12 9; L 3 12 21 12; E 8 3 16 21",
    "home": "L 3 11 12 3 21 11; L 5 10 5 20 19 20 19 10; L 10 20 10 14 14 14 14 20",
    "mail": "R 2 5 22 19 2; L 3 6 12 13 21 6",
    "chat": "R 3 4 21 16 3; P 7 15 7 21 13 15",
    "code": "L 8 6 2 12 8 18; L 16 6 22 12 16 18",
    "search": "C 10 10 7; L 15 15 21 21",
    "user": "C 12 8 4; A 12 21 8 180 360",
    "monitor": "R 2 4 22 16 2; L 12 16 12 20; L 7 20 17 20",
    "keyboard": "R 2 6 22 18 2; D 6 10 1; D 10 10 1; D 14 10 1; D 18 10 1; L 7 14 17 14",
    "cpu": "R 6 6 18 18 2; F 10 10 14 14 0; L 9 2 9 6; L 15 2 15 6; L 9 18 9 22; "
           "L 15 18 15 22; L 2 9 6 9; L 2 15 6 15; L 18 9 22 9; L 18 15 22 15",
    "wifi": "A 12 19 5 225 315; A 12 19 10 225 315; A 12 19 15 225 315; D 12 19 1.5",
    "clock": "C 12 12 9; L 12 7 12 12 15 14",
    "calendar": "R 3 5 21 21 2; L 3 10 21 10; L 8 3 8 7; L 16 3 16 7",
    # system
    "lock": "R 5 11 19 21 2; A 12 8 4 180 360; L 8 8 8 11; L 16 8 16 11",
    "power": "A 12 13 8 -60 240; L 12 3 12 12",
    "settings": "L 4 6 20 6; D 9 6 2.5; L 4 12 20 12; D 15 12 2.5; L 4 18 20 18; D 8 18 2.5",
    "sun": "C 12 12 4; L 12 2 12 4; L 12 20 12 22; L 2 12 4 12; L 20 12 22 12; "
           "L 5 5 6.4 6.4; L 17.6 17.6 19 19; L 5 19 6.4 17.6; L 17.6 6.4 19 5",
    "moon": "D 11 13 9; X 16 8 8",
    "bulb": "C 12 9 6; L 9.5 14.5 9.5 18 14.5 18 14.5 14.5; L 10 21 14 21",
    "refresh": "A 12 12 8 40 320; P 22 5 22 12 15 12",
    "download": "L 12 3 12 15; L 6 10 12 16 18 10; L 4 20 20 20",
    "trash": "L 4 6 20 6; L 9 6 9 3 15 3 15 6; L 6 6 7 21 17 21 18 6",
    "edit": "L 4 20 4 16 16 4 20 8 8 20 4 20",
    "copy": "R 8 8 21 21 2; L 16 8 16 3 3 3 3 16 8 16",
    "paste": "R 5 4 19 21 2; F 9 2 15 6 1; L 9 11 15 11; L 9 15 15 15",
    # symbols
    "star": "P 12 2 14.9 8.6 22 9.3 16.6 14 18.2 21 12 17.3 5.8 21 7.4 14 2 9.3 9.1 8.6",
    "heart": "D 8 9 5; D 16 9 5; P 3.6 11.6 12 21 20.4 11.6 12 8",
    "plus": "L 12 4 12 20; L 4 12 20 12",
    "minus": "L 4 12 20 12",
    "check": "L 4 12 10 18 20 6",
    "close": "L 5 5 19 19; L 19 5 5 19",
    "arrow-left": "L 20 12 4 12; L 10 6 4 12 10 18",
    "arrow-right": "L 4 12 20 12; L 14 6 20 12 14 18",
    "arrow-up": "L 12 20 12 4; L 6 10 12 4 18 10",
    "arrow-down": "L 12 4 12 20; L 6 14 12 20 18 14",
    "grid": "F 4 4 10 10 1; F 14 4 20 10 1; F 4 14 10 20 1; F 14 14 20 20 1",
    "more": "D 5 12 2; D 12 12 2; D 19 12 2",
}


def is_builtin(icon: str) -> bool:
    return icon.startswith(PREFIX)


@functools.lru_cache(maxsize=512)
def glyph(name: str, px: int) -> Image.Image:
    """Alpha mask ("L" image, px x px) of a built-in icon. KeyError if unknown."""
    spec = ICONS[name.removeprefix(PREFIX)]
    ss = 4                                   # supersample for smooth edges
    k = px * ss / 24.0
    img = Image.new("L", (px * ss, px * ss), 0)
    d = ImageDraw.Draw(img)
    w = max(1, round(2 * k))

    def box(cx, cy, r):
        return [(cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k]

    for step in spec.split(";"):
        op, *nums = step.split()
        n = [float(x) for x in nums]
        if op == "L":
            pts = [(n[i] * k, n[i + 1] * k) for i in range(0, len(n), 2)]
            d.line(pts, fill=255, width=w, joint="curve")
            for x, y in pts:                 # round caps and joints
                d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2], fill=255)
        elif op == "P":
            d.polygon([(n[i] * k, n[i + 1] * k) for i in range(0, len(n), 2)], fill=255)
        elif op == "C":
            d.ellipse(box(n[0], n[1], n[2] + 1), outline=255, width=w)
        elif op == "D":
            d.ellipse(box(*n), fill=255)
        elif op == "X":
            d.ellipse(box(*n), fill=0)
        elif op == "E":
            d.ellipse([(n[0] - 1) * k, (n[1] - 1) * k, (n[2] + 1) * k, (n[3] + 1) * k],
                      outline=255, width=w)
        elif op == "A":
            d.arc(box(n[0], n[1], n[2] + 1), n[3], n[4], fill=255, width=w)
        elif op in ("R", "F"):
            rect = [n[0] * k, n[1] * k, n[2] * k, n[3] * k]
            if op == "F":
                d.rounded_rectangle(rect, radius=n[4] * k, fill=255)
            else:
                rect = [rect[0] - w / 2, rect[1] - w / 2, rect[2] + w / 2, rect[3] + w / 2]
                d.rounded_rectangle(rect, radius=n[4] * k + w / 2, outline=255, width=w)
        else:
            raise ValueError(f"bad icon step {step!r}")
    return img.resize((px, px), Image.LANCZOS)


# ---- glyphs from installed fonts: icon = "glyph:<text>" or "glyph:<text>@<font family>" ----
GLYPH = "glyph:"
_SYMBOL_FONT = re.compile(r"emoji|symbol|\bicons?\b|awesome|nerd font|material|dingbat|"
                          r"octicon|powerline|weather|webdings|wingdings|fontello|icomoon", re.I)


def is_glyph(icon: str) -> bool:
    return icon.startswith(GLYPH) and len(icon) > len(GLYPH)


def parse_glyph(icon: str) -> tuple[str, str]:
    """"glyph:X@Family" -> ("X", "Family"); the family is optional."""
    rest = icon[len(GLYPH):]
    at = rest.find("@", 1)
    text, family = (rest[:at], rest[at + 1:].strip()) if at > 0 else (rest, "")
    return text[:8], family[:100]            # an icon is a character, not a paragraph


fc_failures = 0          # bumped when fontconfig did not answer; callers may retry later
_fc_down_until = 0.0


def _fc(*args: str) -> str:
    """Output of a fontconfig tool. OSError if it fails; then fails fast for a while."""
    global fc_failures, _fc_down_until
    if time.monotonic() < _fc_down_until:
        raise OSError("fontconfig is not answering")
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=5).stdout
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        fc_failures += 1
        _fc_down_until = time.monotonic() + 30
        raise OSError(f"{args[0]} failed: {e}") from e


def _parse_charset(text: str) -> list[int]:
    out = []
    for part in text.split():
        lo, _, hi = part.partition("-")
        try:
            out.extend(range(int(lo, 16), int(hi or lo, 16) + 1))
        except ValueError:
            pass
    return out


def _plain(family: str) -> str:
    return family.replace("\\", "").strip().lower()


@functools.lru_cache(maxsize=64)
def _family_file(family: str) -> tuple[str, frozenset]:
    """(font file, code points) of the installed font with this family name.

    ("", empty) if no such font is installed: fontconfig would otherwise hand back
    its nearest fallback. Failures raise and are not cached.
    """
    # in a fontconfig pattern  - : ,  are syntax, and a leading - would be an option
    pattern = re.sub(r"([\\\-:,])", r"\\\1", family)
    out = _fc("fc-match", "-f", "%{file}\t%{family}\t%{charset}", "--", pattern).split("\t")
    if len(out) != 3 or _plain(family) not in [_plain(f) for f in out[1].split(",")]:
        return "", frozenset()
    return out[0], frozenset(_parse_charset(out[2]))


@functools.lru_cache(maxsize=1)
def _preferred() -> dict:
    """Font files in the order fontconfig prefers them for ordinary text."""
    files = _fc("fc-match", "-s", "-f", "%{file}\n", "sans").splitlines()
    return {f: n for n, f in enumerate(files)}


@functools.lru_cache(maxsize=512)
def _file_for(cp: int) -> str:
    """An installed font file that has this code point, "" if none.

    Pictographs come from the colour emoji font when it has them; everything else
    from the font fontconfig would use for text, never from an arbitrary match.
    """
    files = [f for f in _fc("fc-list", f":charset={cp:x}", "-f", "%{file}\n").splitlines() if f]
    if not files:
        return ""
    order = _preferred()

    def rank(f):
        emoji = "emoji" in os.path.basename(f).lower()
        return (not (emoji and cp >= 0x2190), emoji, order.get(f, len(order)),
                not f.lower().endswith((".ttf", ".otf", ".ttc")), f)
    return min(files, key=rank)


def symbol_fonts() -> list[str]:
    """Installed font families that look like icon, symbol or emoji fonts."""
    try:
        names = {f.strip() for f in _fc("fc-list", "-f", "%{family[0]}\n").splitlines()}
    except OSError:
        return []
    return sorted(n for n in names if n and _SYMBOL_FONT.search(n))


def font_chars(family: str, limit: int = 4000) -> list[str]:
    """The pictographic characters of a font (letters, digits and punctuation left out)."""
    try:
        _, cps = _family_file(family)
    except OSError:
        return []
    picked = [cp for cp in sorted(cps) if cp >= 0x2190 or cp in (0xA9, 0xAE)]
    if len(picked) < 20:                       # symbol fonts that sit on ordinary letters
        picked = [cp for cp in sorted(cps) if cp > 0x20 and not 0x7F <= cp < 0xA1]
    return [chr(cp) for cp in picked if not 0xD800 <= cp <= 0xDFFF
            and not 0xFE00 <= cp <= 0xFE0F and cp not in (0x200D, 0x20E3)
            and not 0x1F1E6 <= cp <= 0x1F1FF      # flag halves
            and not 0x1F3FB <= cp <= 0x1F3FF      # skin tone modifiers
            and not 0xE0000 <= cp <= 0xE007F][:limit]


@functools.lru_cache(maxsize=256)
def glyph_image(icon: str, px: int, fg: tuple) -> Image.Image:
    """RGBA px x px picture of a font glyph: coloured for emoji fonts, else drawn in fg."""
    text, family = parse_glyph(icon)
    if not text.strip():
        raise KeyError(icon)
    cp = ord(text[0])
    path = ""
    if family:
        path, cps = _family_file(family)
        if cp not in cps:
            path = ""                          # that font lacks it: find one that has it
    path = path or _file_for(cp)
    if not path:
        raise KeyError(f"no installed font has {text!r}")
    font = None
    for size in (px * 2, 109, 128, 136, 96, 72, 64, 48, 32):   # bitmap fonts: fixed sizes
        try:
            font = ImageFont.truetype(path, size)
            break
        except OSError:
            continue
    if font is None:
        raise KeyError(f"cannot load {path}")
    side = font.size * 4
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    ImageDraw.Draw(canvas).text((side // 2, side // 2), text, font=font, fill=fg + (255,),
                                anchor="mm", embedded_color=True)
    box = canvas.getbbox()
    if not box:
        raise KeyError(f"{text!r} draws nothing")
    art = canvas.crop(box)
    scale = px / max(art.size)
    # scale with premultiplied alpha, or transparent black bleeds into the edges
    art = art.convert("RGBa").resize(
        (max(1, round(art.width * scale)), max(1, round(art.height * scale))),
        Image.LANCZOS).convert("RGBA")
    out = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    out.paste(art, ((px - art.width) // 2, (px - art.height) // 2))
    return out
