"""Tests for DisplayController state machine, deduplication, debouncing, caching, and idle quit."""

from __future__ import annotations

import threading
import time

from roon_cover_display.config import DisplayConfig, LifecycleConfig
from roon_cover_display.controller import DisplayController
from roon_cover_display.models import PlaybackState, TrackInfo, ZoneSnapshot


class FakeImageFetcher:
    def __init__(self, images: dict[str, bytes | None]) -> None:
        self._images = images
        self.calls: list[str] = []

    def fetch_image(self, image_key: str) -> bytes | None:
        self.calls.append(image_key)
        return self._images.get(image_key)


class FakeFramePublisher:
    def __init__(self) -> None:
        self._seq = 0
        self.published: list[tuple[str, bytes]] = []

    def update_frame(self, jpeg_bytes: bytes) -> str:
        self._seq += 1
        url = f"http://192.168.1.20:8765/frame/{self._seq}.jpg"
        self.published.append((url, jpeg_bytes))
        return url


class FakeCastTarget:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.displayed: list[tuple[str, str]] = []
        self.quits: int = 0
        self.event = threading.Event()

    def display_image(self, url: str, title: str = "Now Playing") -> None:
        with self.lock:
            self.displayed.append((url, title))
            self.event.set()

    def quit_if_active(self) -> bool:
        with self.lock:
            self.quits += 1
            self.event.set()
            return True


def _fake_render(snap: ZoneSnapshot, cover: bytes | None, _cfg: DisplayConfig) -> bytes:
    title = snap.track.title if snap.track else ""
    cover_tag = f"{len(cover)}" if cover else "none"
    return f"{snap.state}|{title}|{cover_tag}".encode("utf-8")


def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Condition was not met before timeout")


def test_play_deduplication_and_cover_cache() -> None:
    fetcher = FakeImageFetcher({"album_a": b"ART_A"})
    publisher = FakeFramePublisher()
    cast = FakeCastTarget()
    ctrl = DisplayController(
        image_fetcher=fetcher,
        frame_publisher=publisher,
        cast_target=cast,
        lifecycle_config=LifecycleConfig(
            idle_timeout_seconds=1.0, update_debounce_seconds=0.02
        ),
        render_fn=_fake_render,
    )
    ctrl.start()
    try:
        track1 = ZoneSnapshot(
            zone_id="z1",
            zone_name="Living Room",
            state=PlaybackState.PLAYING,
            track=TrackInfo(title="Track 1", artist="Artist", album="Album A", image_key="album_a"),
        )
        ctrl.on_zone_snapshot(track1)
        _wait_until(lambda: len(cast.displayed) == 1)

        # Duplicate playing update (e.g. seek or metadata-unchanged callback) -> no new cast
        ctrl.on_zone_snapshot(track1)
        time.sleep(0.08)
        assert len(cast.displayed) == 1

        # Transient LOADING state -> ignored, stays casting
        ctrl.on_zone_snapshot(
            ZoneSnapshot(zone_id="z1", zone_name="Living Room", state=PlaybackState.LOADING, track=None)
        )
        time.sleep(0.08)
        assert len(cast.displayed) == 1
        assert cast.quits == 0

        # Next track on the SAME album -> casts new frame, reuses cached cover art without refetch
        track2 = ZoneSnapshot(
            zone_id="z1",
            zone_name="Living Room",
            state=PlaybackState.PLAYING,
            track=TrackInfo(title="Track 2", artist="Artist", album="Album A", image_key="album_a"),
        )
        ctrl.on_zone_snapshot(track2)
        _wait_until(lambda: len(cast.displayed) == 2)
        assert fetcher.calls == ["album_a"]
        assert cast.displayed[1][1] == "Track 2"
    finally:
        ctrl.stop()


def test_rapid_skips_coalesce_via_debounce() -> None:
    fetcher = FakeImageFetcher({"k1": b"1", "k2": b"2", "k3": b"3"})
    publisher = FakeFramePublisher()
    cast = FakeCastTarget()
    ctrl = DisplayController(
        image_fetcher=fetcher,
        frame_publisher=publisher,
        cast_target=cast,
        lifecycle_config=LifecycleConfig(
            idle_timeout_seconds=1.0, update_debounce_seconds=0.1
        ),
        render_fn=_fake_render,
    )
    ctrl.start()
    try:
        for idx in (1, 2, 3):
            ctrl.on_zone_snapshot(
                ZoneSnapshot(
                    zone_id="z1",
                    zone_name="Living Room",
                    state=PlaybackState.PLAYING,
                    track=TrackInfo(title=f"Track {idx}", image_key=f"k{idx}"),
                )
            )
            time.sleep(0.015)

        _wait_until(lambda: len(cast.displayed) == 1)
        time.sleep(0.12)
        assert len(cast.displayed) == 1
        assert cast.displayed[0][1] == "Track 3"
        assert fetcher.calls == ["k3"]
    finally:
        ctrl.stop()


def test_pause_shows_badge_then_idle_quits_and_resume_recasts_same_track() -> None:
    fetcher = FakeImageFetcher({"k1": b"COVER"})
    publisher = FakeFramePublisher()
    cast = FakeCastTarget()
    ctrl = DisplayController(
        image_fetcher=fetcher,
        frame_publisher=publisher,
        cast_target=cast,
        display_config=DisplayConfig(show_paused_badge=True),
        lifecycle_config=LifecycleConfig(
            idle_timeout_seconds=0.15, update_debounce_seconds=0.01
        ),
        render_fn=_fake_render,
    )
    ctrl.start()
    try:
        playing = ZoneSnapshot(
            zone_id="z1",
            zone_name="Living Room",
            state=PlaybackState.PLAYING,
            track=TrackInfo(title="So What", artist="Miles Davis", image_key="k1"),
        )
        paused = ZoneSnapshot(
            zone_id="z1",
            zone_name="Living Room",
            state=PlaybackState.PAUSED,
            track=TrackInfo(title="So What", artist="Miles Davis", image_key="k1"),
        )

        ctrl.on_zone_snapshot(playing)
        _wait_until(lambda: len(cast.displayed) == 1)

        # Pause -> updates frame with paused state, then quits after idle_timeout_seconds
        ctrl.on_zone_snapshot(paused)
        _wait_until(lambda: len(cast.displayed) == 2)
        assert publisher.published[-1][1].startswith(b"paused|So What|")

        _wait_until(lambda: cast.quits == 1)
        assert ctrl.is_casting is False

        # Resuming the EXACT same track after idle quit MUST trigger a fresh cast
        ctrl.on_zone_snapshot(playing)
        _wait_until(lambda: len(cast.displayed) == 3)
        assert ctrl.is_casting is True
        assert publisher.published[-1][1].startswith(b"playing|So What|")
    finally:
        ctrl.stop()


def test_resume_before_idle_timeout_cancels_quit() -> None:
    fetcher = FakeImageFetcher({})
    publisher = FakeFramePublisher()
    cast = FakeCastTarget()
    ctrl = DisplayController(
        image_fetcher=fetcher,
        frame_publisher=publisher,
        cast_target=cast,
        display_config=DisplayConfig(show_paused_badge=False),
        lifecycle_config=LifecycleConfig(
            idle_timeout_seconds=0.25, update_debounce_seconds=0.01
        ),
        render_fn=_fake_render,
    )
    ctrl.start()
    try:
        playing = ZoneSnapshot(
            zone_id="z1",
            zone_name="Living Room",
            state=PlaybackState.PLAYING,
            track=TrackInfo(title="Freddie Freeloader"),
        )
        paused = ZoneSnapshot(
            zone_id="z1",
            zone_name="Living Room",
            state=PlaybackState.PAUSED,
            track=TrackInfo(title="Freddie Freeloader"),
        )

        ctrl.on_zone_snapshot(playing)
        _wait_until(lambda: len(cast.displayed) == 1)

        ctrl.on_zone_snapshot(paused)
        time.sleep(0.08)
        ctrl.on_zone_snapshot(playing)
        time.sleep(0.30)

        assert cast.quits == 0
        assert ctrl.is_casting is True
    finally:
        ctrl.stop()


def test_zero_idle_timeout_quits_immediately_on_stop() -> None:
    fetcher = FakeImageFetcher({})
    publisher = FakeFramePublisher()
    cast = FakeCastTarget()
    ctrl = DisplayController(
        image_fetcher=fetcher,
        frame_publisher=publisher,
        cast_target=cast,
        lifecycle_config=LifecycleConfig(
            idle_timeout_seconds=0.0, update_debounce_seconds=0.01
        ),
        render_fn=_fake_render,
    )
    ctrl.start()
    try:
        ctrl.on_zone_snapshot(
            ZoneSnapshot(
                zone_id="z1",
                zone_name="Living Room",
                state=PlaybackState.PLAYING,
                track=TrackInfo(title="Track A"),
            )
        )
        _wait_until(lambda: len(cast.displayed) == 1)

        ctrl.on_zone_snapshot(
            ZoneSnapshot(zone_id="z1", zone_name="Living Room", state=PlaybackState.STOPPED)
        )
        _wait_until(lambda: cast.quits == 1)
        assert ctrl.is_casting is False
    finally:
        ctrl.stop()


def test_live_settings_hot_reload_and_enable_disable_toggle() -> None:
    fetcher = FakeImageFetcher({"k1": b"ART"})
    publisher = FakeFramePublisher()
    cast = FakeCastTarget()
    statuses: list[tuple[str, bool]] = []

    ctrl = DisplayController(
        image_fetcher=fetcher,
        frame_publisher=publisher,
        cast_target=cast,
        display_config=DisplayConfig(width=1920, height=1080),
        lifecycle_config=LifecycleConfig(
            idle_timeout_seconds=1.0, update_debounce_seconds=0.01
        ),
        render_fn=lambda snap, _c, cfg: f"{cfg.width}x{cfg.height}|{snap.track.title if snap.track else ''}".encode(),
        on_status=lambda msg, err: statuses.append((msg, err)),
    )
    ctrl.start()
    try:
        ctrl.on_zone_snapshot(
            ZoneSnapshot(
                zone_id="z1",
                zone_name="Pixel 10",
                state=PlaybackState.PLAYING,
                track=TrackInfo(title="So What", image_key="k1"),
            )
        )
        _wait_until(lambda: len(cast.displayed) == 1)
        assert publisher.published[-1][1] == b"1920x1080|So What"

        # Changing display resolution live forces immediate re-render & re-cast
        ctrl.update_settings(display_config=DisplayConfig(width=3840, height=2160))
        _wait_until(lambda: len(cast.displayed) == 2)
        assert publisher.published[-1][1] == b"3840x2160|So What"

        # Disabling casting quits active Chromecast session
        ctrl.update_settings(enabled=False)
        _wait_until(lambda: cast.quits == 1)
        assert ctrl.is_casting is False

        # Re-enabling casting immediately casts the current playing snapshot again
        ctrl.update_settings(enabled=True)
        _wait_until(lambda: len(cast.displayed) == 3)
        assert ctrl.is_casting is True
        assert any("So What" in msg and not err for msg, err in statuses)
    finally:
        ctrl.stop()


def test_web_mode_partial_sse_updates_seek_sync_and_jpeg_fallback() -> None:
    class WebPublisher(FakeFramePublisher):
        def __init__(self) -> None:
            super().__init__()
            self.covers: dict[str, bytes] = {}
            self.web_states: list[dict] = []
            self.seeks: list[tuple[int | None, int | None]] = []

        def put_cover(self, image_key: str, image_bytes: bytes) -> str:
            self.covers[image_key] = image_bytes
            return f"http://192.168.1.26:8765/cover/{image_key}.jpg"

        def publish_web_state(self, state: dict) -> str:
            self.web_states.append(state)
            return "http://192.168.1.26:8765/"

        def publish_seek(self, seek_pos: int | None, length_sec: int | None = None) -> None:
            self.seeks.append((seek_pos, length_sec))

    class WebCastTarget(FakeCastTarget):
        def __init__(self, fail_web: bool = False) -> None:
            super().__init__()
            self.fail_web = fail_web
            self.web_urls: list[str] = []

        def ensure_web_display(self, url: str) -> None:
            if self.fail_web:
                raise RuntimeError("DashCast unavailable")
            self.web_urls.append(url)

    fetcher = FakeImageFetcher({"alb1": b"COVER_1", "alb2": b"COVER_2"})
    publisher = WebPublisher()
    cast = WebCastTarget()
    render_calls = 0

    def _counting_render(snap, cover, cfg):
        nonlocal render_calls
        render_calls += 1
        return _fake_render(snap, cover, cfg)

    ctrl = DisplayController(
        image_fetcher=fetcher,
        frame_publisher=publisher,
        cast_target=cast,
        display_config=DisplayConfig(cast_mode="web"),
        lifecycle_config=LifecycleConfig(
            idle_timeout_seconds=1.0, update_debounce_seconds=0.01
        ),
        render_fn=_counting_render,
    )
    ctrl.start()
    try:
        t1 = ZoneSnapshot(
            "z1",
            "Pixel 10",
            PlaybackState.PLAYING,
            TrackInfo("Track 1", "Miles Davis", "Kind of Blue", "alb1", length_seconds=300),
            seek_position=5,
        )
        t2 = ZoneSnapshot(
            "z1",
            "Pixel 10",
            PlaybackState.PLAYING,
            TrackInfo("Track 2", "Miles Davis", "Kind of Blue", "alb1", length_seconds=240),
            seek_position=0,
        )
        ctrl.on_zone_snapshot(t1)
        _wait_until(lambda: len(publisher.web_states) == 1)
        assert render_calls == 0
        assert cast.displayed == []
        assert cast.web_urls == ["http://192.168.1.26:8765/"]

        # Same album next track -> fetches cover zero extra times, publishes SSE with same image_key
        ctrl.on_zone_snapshot(t2)
        _wait_until(lambda: len(publisher.web_states) == 2)
        assert fetcher.calls == ["alb1"]
        assert publisher.web_states[1]["title"] == "Track 2"
        assert publisher.web_states[1]["image_key"] == "alb1"
        assert render_calls == 0

        # Live seek forwarded only for the active zone
        ctrl.on_seek("other_zone", 99, 240)
        ctrl.on_seek("z1", 45, 240)
        assert publisher.seeks == [(45, 240)]

        # If DashCast fails, automatically falls back to JPEG Image mode
        cast.fail_web = True
        t3 = ZoneSnapshot(
            "z1",
            "Pixel 10",
            PlaybackState.PLAYING,
            TrackInfo("Track 3", "Bill Evans", "Explorations", "alb2"),
        )
        ctrl.on_zone_snapshot(t3)
        _wait_until(lambda: len(cast.displayed) == 1)
        assert render_calls == 1
    finally:
        ctrl.stop()


def test_minimal_inline_queue_updates_only_when_enabled() -> None:
    from roon_cover_display.models import QueueItem

    class WebPublisher(FakeFramePublisher):
        def __init__(self) -> None:
            super().__init__()
            self.covers: dict[str, bytes] = {}
            self.web_states: list[dict] = []

        def put_cover(self, image_key: str, image_bytes: bytes) -> str:
            self.covers[image_key] = image_bytes
            return f"http://192.168.1.26:8765/cover/{image_key}.jpg"

        def publish_web_state(self, state: dict) -> str:
            self.web_states.append(state)
            return "http://192.168.1.26:8765/"

    class WebCastTarget(FakeCastTarget):
        def ensure_web_display(self, url: str) -> None:
            pass

    fetcher = FakeImageFetcher({"main": b"MAIN", "q1": b"Q1", "q2": b"Q2"})
    publisher = WebPublisher()
    cast = WebCastTarget()
    ctrl = DisplayController(
        image_fetcher=fetcher,
        frame_publisher=publisher,
        cast_target=cast,
        display_config=DisplayConfig(cast_mode="web", show_queue=False),
        lifecycle_config=LifecycleConfig(
            idle_timeout_seconds=1.0, update_debounce_seconds=0.01
        ),
    )
    ctrl.start()
    try:
        snap = ZoneSnapshot(
            "z1",
            "Pixel 10",
            PlaybackState.PLAYING,
            TrackInfo("Main Track", "Artist", "Album", "main", length_seconds=300),
            queue_items_remaining=5,
        )
        ctrl.on_zone_snapshot(snap)
        _wait_until(lambda: len(publisher.web_states) == 1)
        assert publisher.web_states[-1]["show_queue"] is False
        assert publisher.web_states[-1]["queue_items"] == []

        # Queue update arrives while show_queue=False -> cached, but no extra SSE broadcast
        # Note: Roon's subscribe_queue includes the currently playing track as items[0]
        q_items = [
            QueueItem(0, "Main Track", "Artist", "Album", "main", 300),
            QueueItem(1, "Next 1", "A1", "Alb1", "q1", 210),
            QueueItem(2, "Next 2", "A2", "Alb2", "q2", 180),
            QueueItem(3, "Next 3", "A3", "Alb3", None, 200),
        ]
        ctrl.on_queue("z1", q_items)
        time.sleep(0.06)
        assert len(publisher.web_states) == 1

        # Enabling show_queue live strips current track[0], pushes Next 1 & Next 2, and '+2 more'
        # (queue_items_remaining=5 includes current -> 4 upcoming -> 2 shown + 2 more)
        ctrl.update_settings(display_config=DisplayConfig(cast_mode="web", show_queue=True))
        _wait_until(lambda: len(publisher.web_states) == 2)
        latest = publisher.web_states[-1]
        assert latest["show_queue"] is True
        assert len(latest["queue_items"]) == 2
        assert latest["queue_items"][0]["title"] == "Next 1"
        assert latest["queue_items"][0]["cover_url"] == "http://192.168.1.26:8765/cover/q1.jpg"
        assert latest["queue_items"][1]["title"] == "Next 2"
        assert latest["queue_more_count"] == 2
    finally:
        ctrl.stop()


def test_controller_yields_when_roon_uses_target_chromecast_or_roon_cast_active() -> None:
    from roon_cover_display.chromecast_client import RoonCastActiveError

    class GuardedCastTarget(FakeCastTarget):
        def __init__(self) -> None:
            super().__init__()
            self.device_name = "SONY XRM-65X90L"
            self.is_configured = True
            self.is_owned_app_active = False
            self.is_roon_app_active = False
            self.raise_roon_active = False
            self.web_urls: list[str] = []

        def ensure_web_display(self, url: str) -> None:
            if self.raise_roon_active:
                raise RoonCastActiveError("Roon Cast active")
            self.is_owned_app_active = True
            self.web_urls.append(url)

    class WebPublisher(FakeFramePublisher):
        def put_cover(self, image_key: str, _image_bytes: bytes) -> str:
            return f"http://192.168.1.26:8765/cover/{image_key}.jpg"

        def publish_web_state(self, _state: dict) -> str:
            return "http://192.168.1.26:8765/"

    live_zones: list[ZoneSnapshot] = []
    statuses: list[tuple[str, bool]] = []
    cast = GuardedCastTarget()
    ctrl = DisplayController(
        image_fetcher=FakeImageFetcher({"k1": b"ART"}),
        frame_publisher=WebPublisher(),
        cast_target=cast,
        display_config=DisplayConfig(cast_mode="web"),
        lifecycle_config=LifecycleConfig(idle_timeout_seconds=1.0, update_debounce_seconds=0.01),
        render_fn=_fake_render,
        on_status=lambda msg, err: statuses.append((msg, err)),
        get_zones=lambda: live_zones,
    )
    ctrl.start()
    try:
        # 1. Active zone matches target Chromecast directly -> yields without casting
        tv_snap = ZoneSnapshot(
            zone_id="z_tv",
            zone_name="SONY XRM-65X90L",
            state=PlaybackState.PLAYING,
            track=TrackInfo("Sonata", image_key="k1"),
            output_names=("SONY XRM-65X90L",),
        )
        live_zones[:] = [tv_snap]
        ctrl.on_zone_snapshot(tv_snap)
        _wait_until(lambda: any("yielded" in m.lower() for m, _ in statuses))
        assert cast.web_urls == []
        assert cast.displayed == []
        assert ctrl.is_casting is False
        assert all(not err for _, err in statuses)

        # 2. Another zone plays while target Chromecast raises RoonCastActiveError -> yields, NO JPEG fallback
        live_zones[:] = []
        cast.raise_roon_active = True
        statuses.clear()
        phone_snap = ZoneSnapshot(
            zone_id="z_phone",
            zone_name="Pixel 10",
            state=PlaybackState.PLAYING,
            track=TrackInfo("So What", image_key="k1"),
            output_names=("Pixel 10",),
        )
        ctrl.on_zone_snapshot(phone_snap)
        _wait_until(lambda: any("yielded" in m.lower() for m, _ in statuses))
        assert cast.web_urls == []
        assert cast.displayed == []
        assert ctrl.is_casting is False
        assert all(not err for _, err in statuses)
    finally:
        ctrl.stop()


def test_paused_does_not_hijack_tv_when_external_app_replaced_cover_display() -> None:
    class OwnedAwareCastTarget(FakeCastTarget):
        def __init__(self) -> None:
            super().__init__()
            self.device_name = "SONY XRM-65X90L"
            self.is_configured = True
            self.is_owned_app_active = True
            self.is_roon_app_active = False

        def update_image_if_active(self, url: str, title: str = "Now Playing") -> bool:
            if not self.is_owned_app_active:
                return False
            self.display_image(url, title)
            return True

    cast = OwnedAwareCastTarget()
    ctrl = DisplayController(
        image_fetcher=FakeImageFetcher({"k1": b"ART"}),
        frame_publisher=FakeFramePublisher(),
        cast_target=cast,
        display_config=DisplayConfig(cast_mode="image", show_paused_badge=True),
        lifecycle_config=LifecycleConfig(idle_timeout_seconds=1.0, update_debounce_seconds=0.01),
        render_fn=_fake_render,
    )
    ctrl.start()
    try:
        playing = ZoneSnapshot(
            zone_id="z1",
            zone_name="Pixel 10",
            state=PlaybackState.PLAYING,
            track=TrackInfo("Track 1", image_key="k1"),
        )
        ctrl.on_zone_snapshot(playing)
        _wait_until(lambda: len(cast.displayed) == 1)
        assert ctrl.is_casting is True

        # Simulate TV switching away (e.g. Roon Cast app launching or YouTube opened)
        cast.is_owned_app_active = False
        paused = ZoneSnapshot(
            zone_id="z1",
            zone_name="Pixel 10",
            state=PlaybackState.PAUSED,
            track=TrackInfo("Track 1", image_key="k1"),
        )
        ctrl.on_zone_snapshot(paused)
        _wait_until(lambda: ctrl.is_casting is False)
        time.sleep(0.05)
        # Must NOT have re-cast a paused frame onto the TV
        assert len(cast.displayed) == 1
        assert cast.quits == 0
    finally:
        ctrl.stop()
