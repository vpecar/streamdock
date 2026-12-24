"""Render key tiles (background, icon, label) with Pillow."""
from __future__ import annotations

import functools
import os
import subprocess
import unicodedata

from PIL import Image, ImageColor, ImageDraw, ImageFont

from . import icons

_FALLBACK_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
)


@functools.lru_cache(maxsize=None)
def _font_path(name: str) -> str | None:
    if name and os.path.isfile(name):
        return name
    try:
        out = subprocess.run(["fc-match", "-f", "%{file}", name or "sans:bold"],
                             capture_output=True, text=True, timeout=3).stdout.strip()
        if out and os.path.isfile(out):
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    return next((p for p in _FALLBACK_FONTS if os.path.isfile(p)), None)


@functools.lru_cache(maxsize=256)
def _font(name: str, size: int):
    for path in (_font_path(name), _font_path("")):
        if path:
            try:
                return ImageFont.truetype(path, size)
            except OSError:  # not a font file
                continue
    return ImageFont.load_default()


@functools.lru_cache(maxsize=256)
def font_for(text: str, name: str = "") -> str:
    """name, or another font if that one lacks letters of the text (Japanese, Arabic, ...)."""
    special = sorted({c for c in text if ord(c) > 0x7e and not c.isspace()})
    if not special:
        return name
    try:
        font = _font(name, 24)
        box = bytes(font.getmask("\U0010fffe"))         # what a missing letter looks like
        if all(bytes(font.getmask(c)) != box for c in special):
            return name
        found = subprocess.run(
            ["fc-match", "-f", "%{file}",
             "sans:bold:charset=" + " ".join(f"{ord(c):x}" for c in special)],
            capture_output=True, text=True, timeout=3).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return name
    return found if os.path.isfile(found) else name


@functools.lru_cache(maxsize=128)
def _icon(path: str, mtime: float) -> Image.Image:
    return load_icon(path)


MAX_PIXELS = 40_000_000


def load_icon(src) -> Image.Image:
    """Open an image (path or file object) as a small RGBA image; ValueError if huge."""
    img = Image.open(src)
    if img.width * img.height > MAX_PIXELS:
        raise ValueError("image is too large")
    img.draft("RGB", (512, 512))  # cheap downscale for JPEGs
    img = img.convert("RGBA").convert("RGBa")   # premultiplied: clean edges when scaled
    img.thumbnail((256, 256))
    return img.convert("RGBA")


def _fit_text(draw, text: str, font_name: str, max_w: int, max_h: int, max_size: int):
    for size in range(max_size, 7, -1):
        font = _font(font_name, size)
        box = draw.multiline_textbbox((0, 0), text, font=font, spacing=2, align="center")
        if box[2] - box[0] <= max_w and box[3] - box[1] <= max_h:
            return font
    return _font(font_name, 8)


def _wrap(draw, text: str, font, max_w: int, split_words: bool) -> list[str] | None:
    """Lines no wider than max_w, or None if a word is too long and may not be split."""
    lines = []
    for para in text.split("\n"):
        line = ""
        for word in para.split():
            joined = f"{line} {word}" if line else word
            if draw.textlength(joined, font=font) <= max_w:
                line = joined
                continue
            if draw.textlength(word, font=font) > max_w:
                if not split_words:
                    return None
                for ch in joined[len(line):].lstrip() if not line else " " + word:
                    if line and draw.textlength(line + ch, font=font) > max_w:
                        lines.append(line.rstrip())
                        line = ""
                    line = (line + ch).lstrip()
                continue
            lines.append(line)
            line = word
        if line:
            lines.append(line)
    return lines


def _share(lines: list[str], count: int) -> list[str]:
    """Spread lines over count tiles, top to bottom; fewer lines than tiles go in the middle."""
    if len(lines) < count:
        before = (count - len(lines)) // 2
        lines = [""] * before + lines + [""] * (count - len(lines) - before)
    base, extra = divmod(len(lines), count)
    out, at = [], 0
    for i in range(count):
        n = base + (i < extra)
        out.append("\n".join(lines[at:at + n]))
        at += n
    return out


def wrap_tiles(text: str, count: int, max_w: int, max_h: int, font_name: str = "",
               max_size: int = 24) -> tuple[list[str], int]:
    """Wrap text over count tiles in the largest size that fits: (text per tile, size).

    A line always sits wholly inside one tile, so no letter is cut by the gap between them.
    """
    draw = ImageDraw.Draw(Image.new("L", (1, 1)))

    def fits(tiles, font):
        for t in filter(None, tiles):
            box = draw.multiline_textbbox((0, 0), t, font=font, spacing=2, align="center")
            if box[2] - box[0] > max_w or box[3] - box[1] > max_h:
                return False
        return True

    # rather a smaller size than a split word, down to where it gets hard to read
    for split_words, smallest in ((False, 10), (True, 9)):
        largest = min(max_size, 16) if split_words else max_size
        for size in range(max(largest, smallest), smallest - 1, -1):
            font = _font(font_name, size)
            lines = _wrap(draw, text, font, max_w - 2, split_words)   # 2: measured differently
            if lines is not None and fits(tiles := _share(lines, count), font):
                return tiles, size
    while len(lines) > count:           # too long even so: cut the end off
        lines = lines[:-1]
        last = lines[-1][:-1].rstrip()
        while last and draw.textlength(last + "\u2026", font=font) > max_w - 2:
            last = last[:-1].rstrip()
        tiles = _share(lines[:-1] + [last + "\u2026"], count)
        if fits(tiles, font):
            break
    return tiles, size


def render_song(kind: str, song: dict, size: int, count: int = 3, font: str = "",
                **colours) -> list[Image.Image]:
    """What tiles show while music plays: one tile, or count tiles for the wide kinds.

    song has title, artist, album and art (an image or None). Without a cover the
    song's name is shown in its place.
    """
    art, text = song.get("art"), "\n".join(filter(None, (song["artist"], song["title"])))
    cover = []
    if art and kind in ("cover", "cover-song"):
        side = min(art.size)
        left, top = (art.width - side) // 2, (art.height - side) // 2
        square = art.convert("RGBA").resize((size, size), Image.LANCZOS,
                                            (left, top, left + side, top + side))
        tile = render_tile(size, **colours)
        tile.paste(square, (0, 0), square)
        cover = [tile]
    if kind == "cover" and cover:
        return cover
    if kind in ("title", "artist", "album"):
        text = song[kind] or song["title"]
    if kind not in ("cover-song", "song-wide"):
        parts = [(text, 1)]
    elif song["artist"]:                # the artist on a tile of its own, then the title
        parts = [(song["artist"], 1), (song["title"], count - len(cover) - 1)]
    else:
        parts = [(song["title"], count - len(cover))]
    out = cover
    for text, n in parts:
        face = font_for(text, font)
        texts, px = wrap_tiles(text, n, size - 8, size - 8, face)
        out += [render_tile(size, label=t, font=face, font_size=px, **colours) for t in texts]
    return out


class Banner:
    """Artist and title across a row of tiles, shown once.

    The lines stand still when they fit; a longer one scrolls to its end.
    """
    HOLD = 1.5          # seconds before and after scrolling
    STILL = 5.0         # seconds shown when nothing scrolls
    SPEED = 110.0       # pixels a second, faster if it would take more than MAX_SCROLL
    MAX_SCROLL = 12.0

    def __init__(self, song: dict, sizes: list[int], bg: str = "#000000", fg: str = "#ffffff",
                 font: str = ""):
        self.sizes, self.bg = sizes, bg
        self.width, self.height = sum(sizes), max(sizes)
        lines = [t for t in (song["artist"], song["title"]) if t]
        probe = ImageDraw.Draw(Image.new("L", (1, 1)))
        self.lines = []                 # (picture of the text, its top)
        for i, text in enumerate(lines):
            face = _font(font_for(text, font), 30 if len(lines) > 1 else 40)
            w = round(probe.textlength(text, font=face)) + 16
            img = Image.new("RGB", (max(w, self.width), self.height // len(lines)), bg)
            draw = ImageDraw.Draw(img)
            spots = self._whole_letters(draw, text, face) if w <= self.width else None
            if spots:
                for x, ch in spots:
                    draw.text((x, img.height / 2), ch, font=face, fill=fg, anchor="lm")
            else:
                draw.text((img.width / 2, img.height / 2), text, font=face, fill=fg, anchor="mm")
            self.lines.append((img, i * img.height))
        self.extra = max((img.width for img, _ in self.lines), default=0) - self.width
        self.scroll = min(max(0, self.extra) / self.SPEED, self.MAX_SCROLL)
        self.seconds = self.scroll + 2 * self.HOLD if self.extra > 0 else self.STILL

    def _whole_letters(self, draw, text: str, face) -> list[tuple[float, str]] | None:
        """(x, letter) for centred text with no letter across the gap between two tiles.

        None if it gets too wide so, or for scripts whose letters join or stack.
        """
        if any(unicodedata.combining(c) or 0x590 <= ord(c) < 0x1100 for c in text):
            return None
        edges = [sum(self.sizes[:i + 1]) for i in range(len(self.sizes))]
        x = (self.width - draw.textlength(text, font=face)) / 2
        for _ in range(2):              # the second time centred with the shifts included
            start, at, spots = x, x, []
            for ch in text:
                w = draw.textlength(ch, font=face)
                edge = next((e for e in edges if e > at), None)
                if edge is not None and at + w > edge - 2 and ch != " ":
                    at = edge + 2
                spots.append((at, ch))
                at += w
            x = max(4.0, (self.width - (at - start)) / 2)
        return spots if at <= self.width - 2 else None

    def moving(self, t: float) -> bool:
        return self.HOLD < t < self.HOLD + self.scroll

    def frame(self, t: float) -> list[Image.Image]:
        """The tiles, left to right, t seconds after the start."""
        done = max(0.0, min(1.0, (t - self.HOLD) / self.scroll)) if self.scroll else 0.0
        band = Image.new("RGB", (self.width, self.height), self.bg)
        for img, top in self.lines:
            band.paste(img, (-min(round(done * self.extra), img.width - self.width), top))
        out, x = [], 0
        for size in self.sizes:         # the small slots are a little less high
            top = (self.height - size) // 2
            out.append(band.crop((x, top, x + size, top + size)))
            x += size
        return out


def render_tile(size: int, label: str = "", icon: str = "", bg: str = "#000000",
                fg: str = "#ffffff", font: str = "", font_size: int = 0,
                wrap: bool = False) -> Image.Image:
    try:
        bg_rgb = ImageColor.getrgb(bg)
    except ValueError:
        bg_rgb = (0, 0, 0)
    try:
        fg_rgb = ImageColor.getrgb(fg)
    except ValueError:
        fg_rgb = (255, 255, 255)
    img = Image.new("RGB", (size, size), bg_rgb)
    draw = ImageDraw.Draw(img)
    label = (label or "").strip()
    pad = 4
    text_h = 0
    tfont = None
    if label:
        if icon:
            max_h, max_size = size // 3, font_size or 16
        else:
            max_h, max_size = size - 2 * pad, font_size or 34
        if wrap:
            font = font_for(label, font)
            (label,), max_size = wrap_tiles(label, 1, size - 2 * pad, max_h, font,
                                            min(max_size, font_size or 24))
        tfont = _fit_text(draw, label, font, size - 2 * pad, max_h, max_size)
        box = draw.multiline_textbbox((0, 0), label, font=tfont, spacing=2, align="center")
        text_h = box[3] - box[1]
    if icon:
        path = os.path.expanduser(icon)
        avail_h = size - 2 * pad - (text_h + pad if label else 0)
        try:
            if icons.is_glyph(icon):        # a character of an installed font
                px = max(8, min(size - 2 * pad, avail_h) - (0 if label else 8))
                art = icons.glyph_image(icon, px, tuple(fg_rgb[:3]))
                img.paste(art, ((size - px) // 2, pad + (avail_h - px) // 2), art)
            elif icons.is_builtin(icon):    # drawn in the text colour
                px = max(8, min(size - 2 * pad, avail_h) - (0 if label else 12))
                mask = icons.glyph(icon, px)
                img.paste(Image.new("RGB", (px, px), fg_rgb),
                          ((size - px) // 2, pad + (avail_h - px) // 2), mask)
            else:
                src = _icon(path, os.path.getmtime(path))
                scale = min((size - 2 * pad) / src.width, avail_h / src.height)
                w, h = max(1, round(src.width * scale)), max(1, round(src.height * scale))
                ic = src.resize((w, h), Image.LANCZOS)
                img.paste(ic, ((size - w) // 2, pad + (avail_h - h) // 2), ic)
        except Exception:                   # whatever the icon is, the key still draws
            draw.line([(pad, pad), (size - pad, size - pad)], fill=(255, 0, 0), width=3)
            draw.line([(pad, size - pad), (size - pad, pad)], fill=(255, 0, 0), width=3)
    if label:
        if icon:
            xy = (size / 2, size - pad - text_h / 2)
        else:
            xy = (size / 2, size / 2)
        draw.multiline_text(xy, label, font=tfont, fill=fg_rgb, anchor="mm",
                            spacing=2, align="center")
    return img
