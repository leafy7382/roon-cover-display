"""Pillow-based high-resolution Now Playing frame renderer."""

from __future__ import annotations

import hashlib
import io
import logging
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path

from PIL import (
    Image,
    ImageDraw,
    ImageEnhance,
    ImageFilter,
    ImageFont,
    ImageOps,
    UnidentifiedImageError,
)

from roon_cover_display.config import DisplayConfig
from roon_cover_display.models import PlaybackState, QueueItem, ZoneSnapshot

LOGGER = logging.getLogger(__name__)

_BOLD_FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/SFNS.ttf",
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
)

_REGULAR_FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/SFNS.ttf",
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
)

_CJK_FALLBACK_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
)


def _is_cjk_char(ch: str) -> bool:
    """Return True if a character needs the CJK fallback font."""
    code = ord(ch)
    return (
        0x2E80 <= code <= 0x9FFF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
        or 0xFF00 <= code <= 0xFFEF
    )


def _needs_cjk_fallback(text: str) -> bool:
    """Return True if text contains glyphs unlikely to exist in DejaVu Sans (e.g., CJK)."""
    return any(_is_cjk_char(ch) for ch in text)


@lru_cache(maxsize=64)
def _load_font_cached(
    path_str: str | None, size: int
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if path_str:
        try:
            return ImageFont.truetype(path_str, size=size)
        except OSError:
            LOGGER.debug("Could not load font %s", path_str)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _resolve_font_path(
    preferred: Path | None,
    candidates: tuple[str, ...],
) -> str | None:
    if preferred is not None and preferred.is_file():
        return str(preferred)
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    return None


def _resolve_cjk_font_path() -> str | None:
    for candidate in _CJK_FALLBACK_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


class _FontPair:
    """Primary font plus optional CJK fallback font for mixed-script rendering."""

    def __init__(
        self,
        primary: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        fallback: ImageFont.FreeTypeFont | ImageFont.ImageFont | None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback

    def split_runs(
        self, text: str
    ) -> list[tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont]]:
        if not text:
            return []
        if self.fallback is None or not _needs_cjk_fallback(text):
            return [(text, self.primary)]

        runs: list[tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont]] = []
        buf: list[str] = []
        current_cjk = _is_cjk_char(text[0])
        for ch in text:
            is_cjk = _is_cjk_char(ch)
            if is_cjk != current_cjk and buf:
                runs.append(
                    ("".join(buf), self.fallback if current_cjk else self.primary)
                )
                buf = [ch]
                current_cjk = is_cjk
            else:
                buf.append(ch)
        if buf:
            runs.append(("".join(buf), self.fallback if current_cjk else self.primary))
        return runs


def _get_font_pair(
    size: int,
    *,
    bold: bool,
    config: DisplayConfig,
) -> _FontPair:
    preferred = config.font_bold if bold else config.font_regular
    candidates = _BOLD_FONT_CANDIDATES if bold else _REGULAR_FONT_CANDIDATES
    primary_path = _resolve_font_path(preferred, candidates)
    fallback_path = _resolve_cjk_font_path()
    clamped = max(10, size)
    primary = _load_font_cached(primary_path, clamped)
    fallback = (
        _load_font_cached(fallback_path, clamped)
        if fallback_path and fallback_path != primary_path
        else None
    )
    return _FontPair(primary=primary, fallback=fallback)


def _get_font(
    text: str,
    size: int,
    *,
    bold: bool,
    config: DisplayConfig,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    pair = _get_font_pair(size, bold=bold, config=config)
    if _needs_cjk_fallback(text) and pair.fallback is not None:
        return pair.fallback
    return pair.primary


def _decode_cover_image(cover_bytes: bytes | None) -> Image.Image | None:
    if not cover_bytes:
        return None
    try:
        with Image.open(io.BytesIO(cover_bytes)) as img:
            img.load()
            return ImageOps.exif_transpose(img).convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as err:
        LOGGER.warning("Unable to decode cover art bytes, using fallback: %s", err)
        return None


def _build_gradient_backdrop(width: int, height: int) -> Image.Image:
    """Create a sleek dark charcoal-indigo diagonal gradient for missing cover art."""
    small_w, small_h = 64, 36
    grad = Image.new("RGB", (small_w, small_h))
    px = grad.load()
    assert px is not None
    top_left = (30, 36, 54)
    bottom_right = (11, 13, 21)
    for y in range(small_h):
        ty = y / max(1, small_h - 1)
        for x in range(small_w):
            tx = x / max(1, small_w - 1)
            t = 0.55 * tx + 0.45 * ty
            px[x, y] = (
                int(top_left[0] + (bottom_right[0] - top_left[0]) * t),
                int(top_left[1] + (bottom_right[1] - top_left[1]) * t),
                int(top_left[2] + (bottom_right[2] - top_left[2]) * t),
            )
    return grad.resize((width, height), resample=Image.Resampling.BICUBIC)


def _build_blurred_backdrop(
    cover: Image.Image | None, width: int, height: int
) -> Image.Image:
    if cover is None:
        return _build_gradient_backdrop(width, height).convert("RGBA")

    # Downscale before Gaussian blur for creamy bokeh and fast rendering.
    blur_w = max(160, width // 4)
    blur_h = max(90, height // 4)
    fitted = ImageOps.fit(cover, (blur_w, blur_h), method=Image.Resampling.LANCZOS)
    radius = max(14, int(blur_h * 0.085))
    blurred = fitted.filter(ImageFilter.GaussianBlur(radius=radius))
    blurred = ImageEnhance.Color(blurred).enhance(1.18)
    blurred = ImageEnhance.Brightness(blurred).enhance(0.46)
    backdrop = blurred.resize((width, height), resample=Image.Resampling.BICUBIC).convert(
        "RGBA"
    )

    # Apply a smooth directional scrim (darker on text side) to guarantee legibility
    # even when the cover artwork is very bright or white.
    scrim_small = Image.new("RGBA", (64, 36))
    spx = scrim_small.load()
    assert spx is not None
    for y in range(36):
        vy = abs((y / 35.0) - 0.5) * 2.0  # 0 at vertical center, 1 at edges
        for x in range(64):
            tx = x / 63.0
            alpha = int(95 + 85 * tx + 32 * (vy**1.8))
            spx[x, y] = (8, 10, 16, min(225, alpha))
    scrim = scrim_small.resize((width, height), resample=Image.Resampling.BICUBIC)
    return Image.alpha_composite(backdrop, scrim)


def _build_placeholder_cover(size: int) -> Image.Image:
    """Create a minimalist vinyl-record placeholder when Roon provides no artwork."""
    img = Image.new("RGBA", (size, size), (28, 32, 46, 255))
    draw = ImageDraw.Draw(img)

    cx, cy = size // 2, size // 2
    outer_r = int(size * 0.36)
    draw.ellipse(
        (cx - outer_r, cy - outer_r, cx + outer_r, cy + outer_r),
        fill=(18, 20, 28, 255),
        outline=(68, 76, 98, 255),
        width=max(2, size // 220),
    )

    for frac in (0.31, 0.26, 0.21):
        r = int(size * frac)
        draw.ellipse(
            (cx - r, cy - r, cx + r, cy + r),
            outline=(45, 50, 68, 220),
            width=max(1, size // 350),
        )

    label_r = int(size * 0.125)
    draw.ellipse(
        (cx - label_r, cy - label_r, cx + label_r, cy + label_r),
        fill=(84, 108, 168, 255),
    )
    spindle_r = max(4, int(size * 0.022))
    draw.ellipse(
        (cx - spindle_r, cy - spindle_r, cx + spindle_r, cy + spindle_r),
        fill=(18, 20, 28, 255),
    )
    return img


def _rounded_mask(size: int, radius: int) -> Image.Image:
    scale = 2
    hi_size = size * scale
    hi_radius = radius * scale
    mask = Image.new("L", (hi_size, hi_size), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((0, 0, hi_size - 1, hi_size - 1), radius=hi_radius, fill=255)
    return mask.resize((size, size), resample=Image.Resampling.LANCZOS)


def _composite_cover_card(
    canvas: Image.Image,
    cover: Image.Image | None,
    x: int,
    y: int,
    size: int,
) -> None:
    radius = max(8, int(size * 0.032))
    mask = _rounded_mask(size, radius)

    # Multi-pass soft drop shadow underneath the album cover
    shadow_pad = max(24, int(size * 0.09))
    shadow_box = size + shadow_pad * 2
    shadow = Image.new("RGBA", (shadow_box, shadow_box), (0, 0, 0, 0))
    shadow_shape = Image.new("RGBA", (size, size), (0, 0, 0, 165))
    shadow.paste(shadow_shape, (shadow_pad, shadow_pad), mask)
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(12, int(size * 0.04))))
    shadow_offset_y = max(6, int(size * 0.024))
    canvas.alpha_composite(shadow, (x - shadow_pad, y - shadow_pad + shadow_offset_y))

    if cover is not None:
        art = ImageOps.fit(cover, (size, size), method=Image.Resampling.LANCZOS).convert(
            "RGBA"
        )
    else:
        art = _build_placeholder_cover(size)

    card = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    card.paste(art, (0, 0), mask)

    # Subtle translucent glass rim around the cover edge
    rim = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    rim_draw = ImageDraw.Draw(rim)
    rim_draw.rounded_rectangle(
        (0, 0, size - 1, size - 1),
        radius=radius,
        outline=(255, 255, 255, 42),
        width=max(1, size // 400),
    )
    card = Image.alpha_composite(card, rim)
    canvas.alpha_composite(card, (x, y))


def _font_ascent(font: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> int:
    getmetrics = getattr(font, "getmetrics", None)
    if callable(getmetrics):
        ascent, _descent = getmetrics()
        return int(ascent)
    return 0


def _measure_text_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font_pair: _FontPair,
) -> float:
    return sum(
        float(draw.textlength(run, font=run_font))
        for run, run_font in font_pair.split_runs(text)
    )


def _draw_mixed_text(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    font_pair: _FontPair,
    fill: tuple[int, int, int, int],
) -> None:
    x, y = xy
    primary_ascent = _font_ascent(font_pair.primary)
    for run, run_font in font_pair.split_runs(text):
        run_y = y
        if run_font is not font_pair.primary and primary_ascent > 0:
            run_ascent = _font_ascent(run_font)
            if run_ascent > 0:
                run_y = y + (primary_ascent - run_ascent)
        draw.text((x, run_y), run, font=run_font, fill=fill)
        x += float(draw.textlength(run, font=run_font))


def _truncate_line_with_ellipsis(
    draw: ImageDraw.ImageDraw,
    text: str,
    font_pair: _FontPair,
    max_width: int,
) -> str:
    ellipsis = "…"
    cleaned = text.rstrip()
    if _measure_text_width(draw, cleaned + ellipsis, font_pair) <= max_width:
        return cleaned + ellipsis
    while cleaned and _measure_text_width(draw, cleaned + ellipsis, font_pair) > max_width:
        cleaned = cleaned[:-1].rstrip()
    return (cleaned + ellipsis) if cleaned else ellipsis


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font_pair: _FontPair,
    max_width: int,
    max_lines: int,
) -> list[str]:
    """Wrap text cleanly to max_lines, supporting both spaced Latin and unspaced CJK text."""
    stripped = " ".join(text.split())
    if not stripped or max_lines <= 0:
        return []

    if _measure_text_width(draw, stripped, font_pair) <= max_width:
        return [stripped]

    # Tokenize by spaces; if any single token is wider than max_width (e.g., CJK or long URL),
    # split that token character-by-character.
    raw_words = stripped.split(" ")
    tokens: list[tuple[str, bool]] = []  # (token, preceded_by_space)
    for idx, word in enumerate(raw_words):
        if _measure_text_width(draw, word, font_pair) <= max_width:
            tokens.append((word, idx > 0))
        else:
            for c_idx, ch in enumerate(word):
                tokens.append((ch, idx > 0 and c_idx == 0))

    lines: list[str] = []
    current = ""
    i = 0
    while i < len(tokens):
        tok, needs_space = tokens[i]
        sep = " " if (current and needs_space) else ""
        candidate = f"{current}{sep}{tok}"
        if not current or _measure_text_width(draw, candidate, font_pair) <= max_width:
            current = candidate
            i += 1
        else:
            if len(lines) + 1 >= max_lines:
                remaining = current + sep + tok
                for rem_tok, rem_space in tokens[i + 1 :]:
                    remaining += (" " if rem_space else "") + rem_tok
                lines.append(
                    _truncate_line_with_ellipsis(draw, remaining, font_pair, max_width)
                )
                return lines
            lines.append(current)
            current = ""

    if current:
        if len(lines) >= max_lines:
            lines[-1] = _truncate_line_with_ellipsis(
                draw, f"{lines[-1]} {current}", font_pair, max_width
            )
        else:
            lines.append(current)
    return lines[:max_lines]


def _line_height(font_pair: _FontPair, scale: float) -> int:
    bbox = font_pair.primary.getbbox("Agjpqy")
    raw_h = max(1, bbox[3] - bbox[1])
    return int(raw_h * scale)


def _draw_status_header(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    *,
    x: int,
    y: int,
    max_width: int,
    is_paused: bool,
    zone_name: str,
    config: DisplayConfig,
    scale: float,
    centered_width: int | None = None,
) -> int:
    """Draw the status header ('NOW PLAYING ON <zone>' or 'PAUSED  on <zone>'); returns height."""
    font_size = max(16, int(28 * scale))
    bold_pair = _get_font_pair(font_size, bold=True, config=config)
    reg_pair = _get_font_pair(font_size, bold=False, config=config)
    clean_zone = zone_name.strip() if config.show_zone_name else ""

    if is_paused and config.show_paused_badge:
        pill_font_size = max(15, int(24 * scale))
        pill_font = _get_font("PAUSED", pill_font_size, bold=True, config=config)
        label = "PAUSED"
        text_bbox = draw.textbbox((0, 0), label, font=pill_font)
        text_w = text_bbox[2] - text_bbox[0]
        text_h = text_bbox[3] - text_bbox[1]

        pad_x = max(12, int(20 * scale))
        pad_y = max(7, int(11 * scale))
        icon_w = max(9, int(14 * scale))
        icon_gap = max(7, int(12 * scale))
        pill_w = pad_x * 2 + icon_w + icon_gap + text_w
        pill_h = pad_y * 2 + text_h

        zone_gap = max(12, int(18 * scale))
        prefix_on = "on "
        on_w = _measure_text_width(draw, prefix_on, reg_pair) if clean_zone else 0.0
        zone_display = ""
        zone_w = 0.0
        if clean_zone:
            avail_zone_w = max(40, int(max_width - pill_w - zone_gap - on_w))
            zone_display = clean_zone
            if _measure_text_width(draw, zone_display, bold_pair) > avail_zone_w:
                zone_display = _truncate_line_with_ellipsis(
                    draw, zone_display, bold_pair, avail_zone_w
                )
            zone_w = _measure_text_width(draw, zone_display, bold_pair)

        total_w = int(pill_w + (zone_gap + on_w + zone_w if zone_display else 0))
        pill_x = x if centered_width is None else x + max(0, (centered_width - total_w) // 2)

        overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        odraw.rounded_rectangle(
            (pill_x, y, pill_x + pill_w, y + pill_h),
            radius=pill_h // 2,
            fill=(245, 178, 66, 56),
            outline=(255, 200, 102, 185),
            width=max(1, int(2 * scale)),
        )
        # Draw crisp pause bars ||
        bar_w = max(2, int(4 * scale))
        bar_h = max(9, int(text_h * 0.85))
        bar_x = pill_x + pad_x
        bar_y = y + (pill_h - bar_h) // 2
        bar_color = (255, 212, 128, 255)
        odraw.rounded_rectangle(
            (bar_x, bar_y, bar_x + bar_w, bar_y + bar_h),
            radius=max(1, bar_w // 2),
            fill=bar_color,
        )
        odraw.rounded_rectangle(
            (bar_x + icon_w - bar_w, bar_y, bar_x + icon_w, bar_y + bar_h),
            radius=max(1, bar_w // 2),
            fill=bar_color,
        )
        canvas.alpha_composite(overlay)

        text_x = bar_x + icon_w + icon_gap - text_bbox[0]
        text_y = y + (pill_h - text_h) // 2 - text_bbox[1]
        draw.text((text_x, text_y), label, font=pill_font, fill=(255, 224, 160, 255))

        if zone_display:
            ref_bbox = bold_pair.primary.getbbox("Ag")
            ref_h = max(1, ref_bbox[3] - ref_bbox[1])
            zy = y + (pill_h - ref_h) // 2 - ref_bbox[1]
            zx = pill_x + pill_w + zone_gap
            _draw_mixed_text(draw, (zx, zy), prefix_on, reg_pair, (212, 222, 236, 195))
            _draw_mixed_text(
                draw, (zx + on_w, zy), zone_display, bold_pair, (246, 249, 255, 248)
            )
        return pill_h

    prefix = "NOW PLAYING ON " if clean_zone else "NOW PLAYING"
    prefix_w = _measure_text_width(draw, prefix, bold_pair)
    ref_bbox = bold_pair.primary.getbbox("NOW PLAYING")
    text_h = max(1, ref_bbox[3] - ref_bbox[1])
    dot_r = max(4, int(6 * scale))
    dot_gap = max(10, int(15 * scale))

    zone_display = ""
    zone_w = 0.0
    if clean_zone:
        avail_zone_w = max(40, int(max_width - dot_r * 2 - dot_gap - prefix_w))
        zone_display = clean_zone
        if _measure_text_width(draw, zone_display, bold_pair) > avail_zone_w:
            zone_display = _truncate_line_with_ellipsis(
                draw, zone_display, bold_pair, avail_zone_w
            )
        zone_w = _measure_text_width(draw, zone_display, bold_pair)

    total_w = int(dot_r * 2 + dot_gap + prefix_w + zone_w)
    start_x = x if centered_width is None else x + max(0, (centered_width - total_w) // 2)
    dot_cy = y + text_h // 2
    draw.ellipse(
        (start_x, dot_cy - dot_r, start_x + dot_r * 2, dot_cy + dot_r),
        fill=(124, 198, 255, 240),
    )

    text_x = start_x + dot_r * 2 + dot_gap
    text_y = y - ref_bbox[1]
    shadow_off = max(1, int(2 * scale))
    _draw_mixed_text(draw, (text_x, text_y + shadow_off), prefix, bold_pair, (0, 0, 0, 110))
    _draw_mixed_text(draw, (text_x, text_y), prefix, bold_pair, (190, 214, 240, 215))
    if zone_display:
        _draw_mixed_text(
            draw,
            (text_x + prefix_w, text_y + shadow_off),
            zone_display,
            bold_pair,
            (0, 0, 0, 120),
        )
        _draw_mixed_text(
            draw,
            (text_x + prefix_w, text_y),
            zone_display,
            bold_pair,
            (246, 249, 255, 250),
        )
    return text_h


class _BaseCanvasCache:
    """Thread-safe bounded LRU cache for rendered (backdrop + album cover card) canvases."""

    def __init__(self, maxsize: int = 3) -> None:
        self._lock = threading.Lock()
        self._maxsize = max(1, maxsize)
        self._entries: OrderedDict[tuple[bytes | None, int, int], Image.Image] = OrderedDict()

    def get(self, key: tuple[bytes | None, int, int]) -> Image.Image | None:
        with self._lock:
            img = self._entries.get(key)
            if img is not None:
                self._entries.move_to_end(key)
                return img.copy()
            return None

    def put(self, key: tuple[bytes | None, int, int], img: Image.Image) -> None:
        with self._lock:
            self._entries[key] = img
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_BASE_CANVAS_CACHE = _BaseCanvasCache(maxsize=3)


def _compute_layout_geometry(width: int, height: int) -> tuple[bool, int, int, int, int, int, int | None]:
    """Return (landscape, art_size, art_x, art_y, text_x, text_w, centered_width)."""
    landscape = (width / max(1, height)) >= 1.25
    if landscape:
        art_size = int(min(height * 0.68, width * 0.38))
        art_x = int(width * 0.078)
        art_y = (height - art_size) // 2
        text_x = art_x + art_size + int(width * 0.056)
        text_w = max(120, width - text_x - int(width * 0.072))
        centered_width = None
    else:
        art_size = int(min(width * 0.56, height * 0.44))
        art_x = (width - art_size) // 2
        art_y = int(height * 0.08)
        text_x = int(width * 0.08)
        text_w = max(120, width - text_x * 2)
        centered_width = text_w
    return landscape, art_size, art_x, art_y, text_x, text_w, centered_width


def _get_or_build_base_canvas(
    cover_bytes: bytes | None,
    width: int,
    height: int,
    art_x: int,
    art_y: int,
    art_size: int,
) -> Image.Image:
    """Return a mutable copy of the cached (blurred backdrop + album card) canvas."""
    digest = hashlib.sha256(cover_bytes).digest()[:16] if cover_bytes else None
    cache_key = (digest, width, height)
    cached = _BASE_CANVAS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    cover_img = _decode_cover_image(cover_bytes)
    base = _build_blurred_backdrop(cover_img, width, height)
    _composite_cover_card(base, cover_img, art_x, art_y, art_size)
    _BASE_CANVAS_CACHE.put(cache_key, base)
    return base.copy()


def _format_duration(seconds: int | None) -> str:
    if seconds is None or seconds <= 0:
        return ""
    s = int(seconds)
    h = s // 3600
    m = (s % 3600) // 60
    r = s % 60
    if h > 0:
        return f"{h}:{m:02d}:{r:02d}"
    return f"{m}:{r:02d}"


def _composite_mini_thumb(
    canvas: Image.Image,
    cover_bytes: bytes | None,
    x: int,
    y: int,
    size: int,
    *,
    opacity: float = 1.0,
) -> None:
    radius = max(5, int(size * 0.14))
    mask = _rounded_mask(size, radius)
    cover = _decode_cover_image(cover_bytes)
    if cover is not None:
        art = ImageOps.fit(cover, (size, size), method=Image.Resampling.LANCZOS).convert(
            "RGBA"
        )
    else:
        art = _build_placeholder_cover(size)

    card = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    card.paste(art, (0, 0), mask)
    rim = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(rim).rounded_rectangle(
        (0, 0, size - 1, size - 1),
        radius=radius,
        outline=(255, 255, 255, 42),
        width=1,
    )
    card = Image.alpha_composite(card, rim)
    if opacity < 1.0:
        alpha = card.getchannel("A").point(lambda a: int(a * opacity))
        card.putalpha(alpha)
    canvas.alpha_composite(card, (x, y))


def render_now_playing(
    snapshot: ZoneSnapshot,
    cover_bytes: bytes | None,
    config: DisplayConfig | None = None,
    *,
    queue_items: Sequence[QueueItem] = (),
    queue_covers: Mapping[str, bytes] | None = None,
    queue_total_upcoming: int | None = None,
) -> bytes:
    """Render a full-screen Now Playing JPEG frame for Chromecast."""
    cfg = config or DisplayConfig()
    width, height = cfg.width, cfg.height
    scale = min(width / 1920.0, height / 1080.0)

    (
        landscape,
        art_size,
        art_x,
        art_y,
        text_x,
        text_w,
        centered_width,
    ) = _compute_layout_geometry(width, height)

    canvas = _get_or_build_base_canvas(cover_bytes, width, height, art_x, art_y, art_size)
    draw = ImageDraw.Draw(canvas)

    track = snapshot.track
    title = (track.title if track and track.title else "Nothing Playing").strip()
    artist = (track.artist if track else "").strip()
    album = (track.album if track else "").strip()
    is_paused = snapshot.state == PlaybackState.PAUSED
    visible_queue = list(queue_items[:2]) if (cfg.show_queue and queue_items) else []
    showing_queue = bool(visible_queue) and landscape

    # Typography sizing with slight adjustment for very long titles or inline queue
    if showing_queue:
        title_size = int((48 if len(title) > 36 else 56) * scale)
        artist_size = int(35 * scale)
        album_size = int(27 * scale)
    else:
        title_size = int((54 if len(title) > 36 else 64) * scale)
        artist_size = int(40 * scale)
        album_size = int(31 * scale)

    title_font = _get_font_pair(title_size, bold=True, config=cfg)
    artist_font = _get_font_pair(artist_size, bold=False, config=cfg)
    album_font = _get_font_pair(album_size, bold=False, config=cfg)

    title_lines = _wrap_text(draw, title, title_font, text_w, max_lines=3 if landscape else 2)
    artist_lines = (
        _wrap_text(draw, artist, artist_font, text_w, max_lines=2) if artist else []
    )
    album_lines = (
        _wrap_text(draw, album, album_font, text_w, max_lines=1 if showing_queue else 2)
        if album
        else []
    )

    title_lh = _line_height(title_font, 1.24)
    artist_lh = _line_height(artist_font, 1.30)
    album_lh = _line_height(album_font, 1.32)

    header_h = int((48 if (is_paused and cfg.show_paused_badge) else 32) * scale)
    gap_after_header = int((24 if showing_queue else 30) * scale)
    gap_after_title = int((18 if showing_queue else 26) * scale)
    gap_after_artist = int((10 if showing_queue else 14) * scale)

    block_h = header_h + gap_after_header + len(title_lines) * title_lh
    if artist_lines:
        block_h += gap_after_title + len(artist_lines) * artist_lh
    if album_lines:
        block_h += (gap_after_artist if artist_lines else gap_after_title) + (
            len(album_lines) * album_lh
        )

    queue_block_h = 0
    if showing_queue:
        thumb_0 = max(36, int(68 * scale))
        thumb_1 = max(32, int(58 * scale))
        queue_block_h = int(28 * scale) + int(22 * scale) + int(36 * scale) + thumb_0
        if len(visible_queue) > 1:
            queue_block_h += int(18 * scale) + thumb_1
        block_h += queue_block_h

    if landscape:
        cursor_y = max(int(height * 0.08), art_y + (art_size - block_h) // 2)
    else:
        remaining_top = art_y + art_size + int(height * 0.05)
        remaining_h = max(block_h, height - remaining_top - int(height * 0.08))
        cursor_y = remaining_top + max(0, (remaining_h - block_h) // 2)

    used_header_h = _draw_status_header(
        canvas,
        draw,
        x=text_x,
        y=cursor_y,
        max_width=text_w,
        is_paused=is_paused,
        zone_name=snapshot.zone_name,
        config=cfg,
        scale=scale,
        centered_width=centered_width,
    )
    cursor_y += used_header_h + gap_after_header

    def _draw_lines(
        lines: list[str],
        font_pair: _FontPair,
        line_h: int,
        fill: tuple[int, int, int, int],
    ) -> None:
        nonlocal cursor_y
        for line in lines:
            if centered_width is not None:
                lw = int(_measure_text_width(draw, line, font_pair))
                lx = text_x + max(0, (centered_width - lw) // 2)
            else:
                lx = text_x
            # Subtle soft text shadow for crispness on bright covers
            shadow_off = max(1, int(2 * scale))
            _draw_mixed_text(
                draw, (lx, cursor_y + shadow_off), line, font_pair, (0, 0, 0, 120)
            )
            _draw_mixed_text(draw, (lx, cursor_y), line, font_pair, fill)
            cursor_y += line_h

    _draw_lines(title_lines, title_font, title_lh, (255, 255, 255, 252))

    if artist_lines:
        cursor_y += gap_after_title
        _draw_lines(artist_lines, artist_font, artist_lh, (232, 238, 248, 232))

    if album_lines:
        cursor_y += gap_after_artist if artist_lines else gap_after_title
        _draw_lines(album_lines, album_font, album_lh, (186, 196, 214, 198))

    if showing_queue:
        cursor_y += int(28 * scale)
        div_overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        ImageDraw.Draw(div_overlay).line(
            (text_x, cursor_y, text_x + text_w, cursor_y),
            fill=(255, 255, 255, 38),
            width=max(1, int(1.5 * scale)),
        )
        canvas.alpha_composite(div_overlay)
        cursor_y += int(20 * scale)

        q_hdr_font = _get_font_pair(int(20 * scale), bold=True, config=cfg)
        q_meta_font = _get_font_pair(int(19 * scale), bold=False, config=cfg)
        _draw_mixed_text(
            draw, (text_x, cursor_y), "UP NEXT", q_hdr_font, (150, 202, 250, 220)
        )
        total_remaining = (
            queue_total_upcoming
            if queue_total_upcoming is not None
            else max(snapshot.queue_items_remaining, len(queue_items))
        )
        more_count = max(0, total_remaining - len(visible_queue))
        if more_count > 0:
            more_label = f"+{more_count} more"
            mw = _measure_text_width(draw, more_label, q_meta_font)
            _draw_mixed_text(
                draw,
                (text_x + text_w - mw, cursor_y),
                more_label,
                q_meta_font,
                (176, 188, 208, 165),
            )
        cursor_y += int(36 * scale)

        q_covers = queue_covers or {}
        for idx, q_item in enumerate(visible_queue):
            is_primary = idx == 0
            thumb_sz = max(36, int((68 if is_primary else 58) * scale))
            fade = 1.0 if is_primary else 0.62
            thumb_bytes = q_covers.get(q_item.image_key) if q_item.image_key else None
            _composite_mini_thumb(
                canvas, thumb_bytes, text_x, cursor_y, thumb_sz, opacity=fade
            )

            qt_font = _get_font_pair(
                int((24 if is_primary else 22) * scale), bold=True, config=cfg
            )
            qa_font = _get_font_pair(
                int((20 if is_primary else 19) * scale), bold=False, config=cfg
            )
            qd_font = _get_font_pair(int(19 * scale), bold=False, config=cfg)

            dur_str = _format_duration(q_item.length_seconds)
            dur_w = int(_measure_text_width(draw, dur_str, qd_font)) if dur_str else 0
            qtx = text_x + thumb_sz + int(20 * scale)
            qtw = max(80, text_w - thumb_sz - int(28 * scale) - dur_w)

            q_title = q_item.title
            if _measure_text_width(draw, q_title, qt_font) > qtw:
                q_title = _truncate_line_with_ellipsis(draw, q_title, qt_font, qtw)
            _draw_mixed_text(
                draw,
                (qtx, cursor_y + int((4 if is_primary else 2) * scale)),
                q_title,
                qt_font,
                (246, 249, 255, int(244 * fade)),
            )

            if q_item.artist:
                q_artist = q_item.artist
                if _measure_text_width(draw, q_artist, qa_font) > qtw:
                    q_artist = _truncate_line_with_ellipsis(draw, q_artist, qa_font, qtw)
                _draw_mixed_text(
                    draw,
                    (qtx, cursor_y + int((35 if is_primary else 30) * scale)),
                    q_artist,
                    qa_font,
                    (186, 198, 216, int(196 * fade)),
                )

            if dur_str:
                _draw_mixed_text(
                    draw,
                    (
                        text_x + text_w - dur_w,
                        cursor_y + int((10 if is_primary else 6) * scale),
                    ),
                    dur_str,
                    qd_font,
                    (176, 188, 208, int(176 * fade)),
                )

            cursor_y += thumb_sz + int(18 * scale)

    out = io.BytesIO()
    canvas.convert("RGB").save(
        out,
        format="JPEG",
        quality=cfg.jpeg_quality,
        optimize=True,
        progressive=False,
    )
    return out.getvalue()
