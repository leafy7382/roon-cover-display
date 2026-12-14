"""Tests for the Pillow Now Playing frame renderer."""

from __future__ import annotations

import io

from PIL import Image, ImageChops

from roon_cover_display.config import DisplayConfig
from roon_cover_display.models import PlaybackState, TrackInfo, ZoneSnapshot
from roon_cover_display.renderer import render_now_playing


def _make_sample_cover(color: tuple[int, int, int] = (220, 90, 45)) -> bytes:
    img = Image.new("RGB", (600, 600), color)
    # Add geometric contrast so blur/cover pixels are visually distinct
    for y in range(200, 400):
        for x in range(200, 400):
            img.putpixel((x, y), (30, 140, 210))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _decode_jpeg(data: bytes) -> Image.Image:
    with Image.open(io.BytesIO(data)) as img:
        assert img.format == "JPEG"
        img.load()
        return img.copy()


def test_render_default_1080p_with_cover_art() -> None:
    snap = ZoneSnapshot(
        zone_id="z1",
        zone_name="Living Room",
        state=PlaybackState.PLAYING,
        track=TrackInfo(
            title="So What",
            artist="Miles Davis",
            album="Kind of Blue",
            image_key="abc123",
        ),
    )
    jpeg = render_now_playing(snap, _make_sample_cover(), DisplayConfig())
    img = _decode_jpeg(jpeg)
    assert img.size == (1920, 1080)
    assert img.mode == "RGB"
    assert len(jpeg) > 10_000


def test_render_fallback_for_missing_or_corrupt_cover() -> None:
    snap = ZoneSnapshot(
        zone_id="z1",
        zone_name="Study",
        state=PlaybackState.PLAYING,
        track=TrackInfo(title="No Artwork Track", artist="Unknown Artist", album="Single"),
    )
    cfg = DisplayConfig(width=1280, height=720)
    jpeg_none = render_now_playing(snap, None, cfg)
    jpeg_corrupt = render_now_playing(snap, b"not-a-valid-image", cfg)

    img_none = _decode_jpeg(jpeg_none)
    img_corrupt = _decode_jpeg(jpeg_corrupt)
    assert img_none.size == (1280, 720)
    assert img_corrupt.size == (1280, 720)


def test_paused_badge_changes_rendered_output() -> None:
    cover = _make_sample_cover()
    cfg = DisplayConfig(width=1024, height=600, show_paused_badge=True)
    track = TrackInfo(title="Blue in Green", artist="Miles Davis", album="Kind of Blue")

    playing = render_now_playing(
        ZoneSnapshot(zone_id="z1", zone_name="Living Room", state=PlaybackState.PLAYING, track=track),
        cover,
        cfg,
    )
    paused = render_now_playing(
        ZoneSnapshot(zone_id="z1", zone_name="Living Room", state=PlaybackState.PAUSED, track=track),
        cover,
        cfg,
    )

    diff = ImageChops.difference(_decode_jpeg(playing), _decode_jpeg(paused))
    assert diff.getbbox() is not None


def test_long_titles_and_cjk_unicode_render_cleanly() -> None:
    cover = _make_sample_cover((40, 80, 160))
    cfg = DisplayConfig(width=1280, height=720)
    snap = ZoneSnapshot(
        zone_id="z2",
        zone_name="書斎",
        state=PlaybackState.PLAYING,
        track=TrackInfo(
            title="夜に駆ける — A Remarkably Long Classical & Multilingual Symphony Movement Title in D Minor Op. 42",
            artist="YOASOBI / 宇多田ヒカル & Philharmonic Orchestra",
            album="THE BOOK (Deluxe Anniversary Collector's Edition)",
        ),
    )
    jpeg = render_now_playing(snap, cover, cfg)
    img = _decode_jpeg(jpeg)
    assert img.size == (1280, 720)


def test_square_or_portrait_layout_renders() -> None:
    cover = _make_sample_cover((90, 150, 90))
    cfg = DisplayConfig(width=800, height=800)
    snap = ZoneSnapshot(
        zone_id="z3",
        zone_name="Desk",
        state=PlaybackState.PLAYING,
        track=TrackInfo(title="Nardis", artist="Bill Evans Trio", album="Explorations"),
    )
    jpeg = render_now_playing(snap, cover, cfg)
    assert _decode_jpeg(jpeg).size == (800, 800)


def test_mixed_script_font_runs_split_cjk_and_latin() -> None:
    from roon_cover_display.renderer import _get_font_pair

    pair = _get_font_pair(48, bold=True, config=DisplayConfig())
    if pair.fallback is not None:
        runs = pair.split_runs("夜に駆ける — Racing Into the Night")
        assert len(runs) == 2
        assert runs[0] == ("夜に駆ける", pair.fallback)
        assert runs[1] == (" — Racing Into the Night", pair.primary)


def test_show_zone_name_renders_in_header_not_corner() -> None:
    cover = _make_sample_cover((40, 60, 120))
    snap = ZoneSnapshot(
        zone_id="z1",
        zone_name="Pixel 10",
        state=PlaybackState.PLAYING,
        track=TrackInfo(title="So What", artist="Miles Davis", album="Kind of Blue"),
    )
    with_zone = _decode_jpeg(
        render_now_playing(snap, cover, DisplayConfig(width=1280, height=720, show_zone_name=True))
    )
    without_zone = _decode_jpeg(
        render_now_playing(snap, cover, DisplayConfig(width=1280, height=720, show_zone_name=False))
    )
    diff = ImageChops.difference(with_zone, without_zone)
    bbox = diff.getbbox()
    assert bbox is not None
    # Difference should be in the middle-upper header band, not in the bottom-right corner
    assert bbox[3] < int(720 * 0.75)


def test_base_canvas_cache_reuses_artwork_across_tracks_on_same_album(monkeypatch) -> None:
    from roon_cover_display import renderer

    renderer._BASE_CANVAS_CACHE.clear()
    backdrop_calls = 0
    orig_backdrop = renderer._build_blurred_backdrop

    def _counting_backdrop(*args, **kwargs):
        nonlocal backdrop_calls
        backdrop_calls += 1
        return orig_backdrop(*args, **kwargs)

    monkeypatch.setattr(renderer, "_build_blurred_backdrop", _counting_backdrop)

    cover_a = _make_sample_cover((180, 60, 40))
    cover_b = _make_sample_cover((40, 120, 180))
    cfg = DisplayConfig(width=1280, height=720)

    t1 = ZoneSnapshot("z1", "Pixel 10", PlaybackState.PLAYING, TrackInfo("Track 1", "Artist", "Album A"))
    t2 = ZoneSnapshot("z1", "Pixel 10", PlaybackState.PLAYING, TrackInfo("Track 2", "Artist", "Album A"))
    t3 = ZoneSnapshot("z1", "Pixel 10", PlaybackState.PLAYING, TrackInfo("Track 1", "Artist", "Album B"))

    f1 = render_now_playing(t1, cover_a, cfg)
    f2 = render_now_playing(t2, cover_a, cfg)
    assert backdrop_calls == 1  # Same album art reused base canvas!
    assert ImageChops.difference(_decode_jpeg(f1), _decode_jpeg(f2)).getbbox() is not None

    # Switching to a different album triggers a fresh backdrop/cover build
    render_now_playing(t3, cover_b, cfg)
    assert backdrop_calls == 2


def test_render_minimal_inline_queue_option() -> None:
    from roon_cover_display.models import QueueItem

    cover = _make_sample_cover((190, 80, 60))
    q_cover = _make_sample_cover((30, 80, 160))
    snap = ZoneSnapshot(
        zone_id="z1",
        zone_name="Pixel 10",
        state=PlaybackState.PLAYING,
        track=TrackInfo("Cello Concerto: II. Adagio", "Jacqueline du Pré", "Dvořák"),
        queue_items_remaining=14,
    )
    q_items = [
        QueueItem(1, "III. Finale: Allegro moderato", "Jacqueline du Pré", "Dvořák", "qk1", 771),
        QueueItem(2, "夜に駆ける — Blue in Green", "Miles Davis", "Kind of Blue", "qk2", 337),
    ]

    without_q = _decode_jpeg(
        render_now_playing(
            snap,
            cover,
            DisplayConfig(width=1280, height=720, show_queue=False),
            queue_items=q_items,
            queue_covers={"qk1": cover, "qk2": q_cover},
        )
    )
    with_q = _decode_jpeg(
        render_now_playing(
            snap,
            cover,
            DisplayConfig(width=1280, height=720, show_queue=True),
            queue_items=q_items,
            queue_covers={"qk1": cover, "qk2": q_cover},
        )
    )
    assert with_q.size == (1280, 720)
    assert ImageChops.difference(without_q, with_q).getbbox() is not None

