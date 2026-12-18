"""Render key tiles (background, icon, label) with Pillow."""
from __future__ import annotations

import functools
import os
import subprocess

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


def render_tile(size: int, label: str = "", icon: str = "", bg: str = "#000000",
                fg: str = "#ffffff", font: str = "", font_size: int = 0) -> Image.Image:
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
