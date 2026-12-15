"""Playback-to-Chromecast orchestration controller with debounce, deduplication, and idle timeout."""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from roon_cover_display.chromecast_client import RoonCastActiveError
from roon_cover_display.config import DisplayConfig, LifecycleConfig
from roon_cover_display.models import (
    PlaybackState,
    QueueItem,
    VisualFrameKey,
    ZoneSnapshot,
)
from roon_cover_display.renderer import render_now_playing

LOGGER = logging.getLogger(__name__)


class ImageFetcher(Protocol):
    def fetch_image(self, image_key: str) -> bytes | None: ...


class FramePublisher(Protocol):
    def update_frame(self, jpeg_bytes: bytes) -> str: ...


class CastTarget(Protocol):
    def display_image(self, url: str, title: str = "Now Playing") -> None: ...
    def quit_if_active(self) -> bool: ...


RenderFn = Callable[..., bytes]


StatusCallback = Callable[[str, bool], None]


def select_upcoming_queue_items(
    snapshot: ZoneSnapshot, raw_queue: Sequence[QueueItem]
) -> tuple[tuple[QueueItem, ...], int]:
    """Strip the currently playing track from Roon's subscribe_queue list and compute '+N more'.

    Roon's ``subscribe_queue`` includes the currently playing item as ``items[0]`` and
    includes it in ``zone.queue_items_remaining``.
    """
    if not raw_queue:
        return (), 0

    items = list(raw_queue)
    stripped_current = False
    track = snapshot.track
    if track is not None:
        head = items[0]
        same_title = head.title.strip().lower() == track.title.strip().lower()
        same_art = (
            head.image_key is None
            or track.image_key is None
            or head.image_key == track.image_key
        )
        same_len = (
            head.length_seconds is None
            or track.length_seconds is None
            or head.length_seconds == track.length_seconds
        )
        if same_title and same_art and same_len:
            items = items[1:]
            stripped_current = True

    if stripped_current:
        total_upcoming = max(len(items), max(0, snapshot.queue_items_remaining - 1))
    else:
        total_upcoming = max(len(items), snapshot.queue_items_remaining)

    return tuple(items), total_upcoming


class DisplayController:
    """Single-worker state machine linking Roon zone updates to Chromecast frames."""

    def __init__(
        self,
        *,
        image_fetcher: ImageFetcher,
        frame_publisher: FramePublisher,
        cast_target: CastTarget,
        display_config: DisplayConfig | None = None,
        lifecycle_config: LifecycleConfig | None = None,
        render_fn: RenderFn = render_now_playing,
        clock: Callable[[], float] = time.monotonic,
        enabled: bool = True,
        on_status: StatusCallback | None = None,
        get_zones: Callable[[], Sequence[ZoneSnapshot]] | None = None,
    ) -> None:
        self._image_fetcher = image_fetcher
        self._frame_publisher = frame_publisher
        self._cast_target = cast_target
        self._display_config = display_config or DisplayConfig()
        self._lifecycle = lifecycle_config or LifecycleConfig()
        self._render_fn = render_fn
        self._clock = clock
        self._enabled = enabled
        self._on_status = on_status
        self._get_zones = get_zones

        self._cond = threading.Condition()
        self._stop_requested = False
        self._quit_on_stop = False
        self._pending_snapshot: ZoneSnapshot | None = None
        self._pending_deadline: float | None = None
        self._idle_deadline: float | None = None
        self._force_quit_requested = False

        self._is_casting = False
        self._last_cast_key: VisualFrameKey | None = None
        self._last_playing_snapshot: ZoneSnapshot | None = None
        self._last_snapshot: ZoneSnapshot | None = None
        self._queue_by_zone: dict[str, tuple[QueueItem, ...]] = {}
        self._cover_cache: OrderedDict[str, bytes] = OrderedDict()

        self._thread: threading.Thread | None = None

    def _report_status(self, message: str, *, is_error: bool = False) -> None:
        if self._on_status is not None:
            try:
                self._on_status(message, is_error)
            except Exception as err:
                LOGGER.debug("Status callback error: %s", err)

    def _target_label(self) -> str:
        is_configured = getattr(self._cast_target, "is_configured", True)
        if not is_configured:
            return "Preview Only"
        return str(getattr(self._cast_target, "device_name", "Chromecast"))

    def _is_target_used_by_roon(self, snapshot: ZoneSnapshot) -> bool:
        """Return True when Roon is actively using the target Chromecast as a Cast app or zone."""
        if not getattr(self._cast_target, "is_configured", True):
            return False
        if getattr(self._cast_target, "is_roon_app_active", False):
            return True

        target_name = str(getattr(self._cast_target, "device_name", "") or "").strip().lower()
        if not target_name or target_name == "unconfigured":
            return False

        def _matches(snap: ZoneSnapshot) -> bool:
            if snap.zone_name.strip().lower() == target_name:
                return True
            return any(out.strip().lower() == target_name for out in snap.output_names)

        active_states = (PlaybackState.PLAYING, PlaybackState.LOADING)
        if snapshot.state in active_states and _matches(snapshot):
            return True

        if self._get_zones is not None:
            try:
                for zone in self._get_zones():
                    if zone.state in active_states and _matches(zone):
                        return True
            except Exception as err:
                LOGGER.debug("Failed inspecting live Roon zones: %s", err)

        return False

    def _yield_to_roon_cast(self) -> None:
        with self._cond:
            self._is_casting = False
            self._last_cast_key = None
            self._idle_deadline = None
        target = self._target_label()
        LOGGER.info("Roon Cast is active on '%s'; yielding cover display", target)
        self._report_status(
            f"Roon Cast active on {target} — cover display yielded",
            is_error=False,
        )

    def update_settings(
        self,
        *,
        display_config: DisplayConfig | None = None,
        lifecycle_config: LifecycleConfig | None = None,
        enabled: bool | None = None,
        force_refresh: bool = False,
    ) -> None:
        """Apply updated display/lifecycle/enabled settings live without restarting."""
        now = self._clock()
        should_refresh = force_refresh
        became_disabled = False

        with self._cond:
            if display_config is not None and display_config != self._display_config:
                self._display_config = display_config
                should_refresh = True
            if lifecycle_config is not None:
                self._lifecycle = lifecycle_config
            if enabled is not None and enabled != self._enabled:
                self._enabled = enabled
                if not enabled:
                    became_disabled = True
                    self._idle_deadline = None
                    self._pending_snapshot = None
                    self._pending_deadline = None
                    self._force_quit_requested = True
                else:
                    should_refresh = True

            if became_disabled:
                self._cond.notify_all()
            elif should_refresh and self._enabled:
                self._last_cast_key = None
                if self._last_snapshot is not None:
                    self._pending_snapshot = self._last_snapshot
                    self._pending_deadline = now
                self._cond.notify_all()

        if became_disabled:
            self._report_status("Casting paused in Settings", is_error=False)

    @property
    def is_casting(self) -> bool:
        with self._cond:
            return self._is_casting

    def start(self) -> None:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_requested = False
            self._quit_on_stop = False
            self._thread = threading.Thread(
                target=self._run_loop,
                name="display-controller",
                daemon=True,
            )
            self._thread.start()

    def stop(self, *, quit_active: bool = False) -> None:
        with self._cond:
            self._stop_requested = True
            self._quit_on_stop = quit_active
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
        with self._cond:
            self._thread = None

    def on_zone_snapshot(self, snapshot: ZoneSnapshot) -> None:
        """Enqueue a Roon zone snapshot without blocking the caller thread."""
        now = self._clock()
        with self._cond:
            if self._stop_requested:
                return
            self._last_snapshot = snapshot
            if not self._enabled:
                return
            # If playback resumed, cancel any armed idle timer immediately so it cannot
            # fire during the debounce window.
            if snapshot.state == PlaybackState.PLAYING:
                self._idle_deadline = None
            self._pending_snapshot = snapshot
            self._pending_deadline = now + self._lifecycle.update_debounce_seconds
            self._cond.notify_all()

    def _get_cover_bytes(self, image_key: str | None) -> bytes | None:
        if not image_key:
            return None
        cached = self._cover_cache.get(image_key)
        if cached is not None:
            self._cover_cache.move_to_end(image_key)
            return cached

        data = self._image_fetcher.fetch_image(image_key)
        if data:
            self._cover_cache[image_key] = data
            self._cover_cache.move_to_end(image_key)
            while len(self._cover_cache) > self._lifecycle.cover_cache_size:
                self._cover_cache.popitem(last=False)
        return data

    def on_seek(
        self,
        zone_id: str,
        seek_position: int | None,
        length_seconds: int | None = None,
    ) -> None:
        """Forward live seek ticks over SSE when Web mode is actively displaying this zone."""
        with self._cond:
            if not self._enabled or not self._is_casting:
                return
            if self._display_config.cast_mode != "web":
                return
            active = self._last_playing_snapshot
            if active is None or active.zone_id != zone_id:
                return
        publish_seek = getattr(self._frame_publisher, "publish_seek", None)
        if callable(publish_seek):
            publish_seek(seek_position, length_seconds)

    def on_queue(self, zone_id: str, items: Sequence[QueueItem]) -> None:
        """Update cached upcoming queue items for zone_id without blocking caller."""
        now = self._clock()
        new_items = tuple(items)
        with self._cond:
            if self._stop_requested:
                return
            old_raw = self._queue_by_zone.get(zone_id, ())
            self._queue_by_zone[zone_id] = new_items
            if not self._enabled or not self._display_config.show_queue:
                return
            active = self._last_snapshot
            if (
                active is not None
                and active.zone_id == zone_id
                and active.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
                and new_items[:3] != old_raw[:3]
            ):
                self._pending_snapshot = active
                self._pending_deadline = now + self._lifecycle.update_debounce_seconds
                self._cond.notify_all()

    def _upcoming_for_snapshot(
        self, snapshot: ZoneSnapshot
    ) -> tuple[tuple[QueueItem, ...], int]:
        with self._cond:
            raw = self._queue_by_zone.get(snapshot.zone_id, ())
        return select_upcoming_queue_items(snapshot, raw)

    def _render_and_cast_image(
        self, snapshot: ZoneSnapshot, *, launch_if_inactive: bool = True
    ) -> bool:
        with self._cond:
            display_cfg = self._display_config
        upcoming, total_upcoming = self._upcoming_for_snapshot(snapshot)
        image_key = snapshot.track.image_key if snapshot.track else None
        cover_bytes = self._get_cover_bytes(image_key)
        if display_cfg.show_queue and upcoming:
            queue_covers: dict[str, bytes] = {}
            for item in upcoming[:2]:
                if item.image_key:
                    q_bytes = self._get_cover_bytes(item.image_key)
                    if q_bytes:
                        queue_covers[item.image_key] = q_bytes
            jpeg_bytes = self._render_fn(
                snapshot,
                cover_bytes,
                display_cfg,
                queue_items=upcoming,
                queue_covers=queue_covers,
                queue_total_upcoming=total_upcoming,
            )
        else:
            jpeg_bytes = self._render_fn(snapshot, cover_bytes, display_cfg)
        frame_url = self._frame_publisher.update_frame(jpeg_bytes)
        title = snapshot.track.title if snapshot.track and snapshot.track.title else "Now Playing"
        if not launch_if_inactive:
            update_if_active = getattr(self._cast_target, "update_image_if_active", None)
            if callable(update_if_active):
                return bool(update_if_active(frame_url, title=title))
        self._cast_target.display_image(frame_url, title=title)
        return True

    def _render_and_cast_web(
        self, snapshot: ZoneSnapshot, *, launch_if_inactive: bool = True
    ) -> bool:
        """Push partial JSON state over SSE and ensure DashCast is showing our web UI."""
        publish_web_state = getattr(self._frame_publisher, "publish_web_state", None)
        put_cover = getattr(self._frame_publisher, "put_cover", None)
        ensure_web_display = getattr(self._cast_target, "ensure_web_display", None)
        if not (callable(publish_web_state) and callable(ensure_web_display)):
            return False

        with self._cond:
            display_cfg = self._display_config
        upcoming, total_upcoming = self._upcoming_for_snapshot(snapshot)

        track = snapshot.track
        image_key = track.image_key if track else None
        cover_url: str | None = None
        if image_key and callable(put_cover):
            cover_bytes = self._get_cover_bytes(image_key)
            if cover_bytes:
                cover_url = str(put_cover(image_key, cover_bytes))

        serialized_queue: list[dict[str, Any]] = []
        queue_more_count = 0
        if display_cfg.show_queue and upcoming:
            for item in upcoming[:2]:
                q_cover_url: str | None = None
                if item.image_key and callable(put_cover):
                    q_bytes = self._get_cover_bytes(item.image_key)
                    if q_bytes:
                        q_cover_url = str(put_cover(item.image_key, q_bytes))
                serialized_queue.append(
                    {
                        "queue_item_id": item.queue_item_id,
                        "title": item.title,
                        "artist": item.artist,
                        "album": item.album,
                        "image_key": item.image_key,
                        "cover_url": q_cover_url,
                        "length_seconds": item.length_seconds,
                    }
                )
            queue_more_count = max(0, total_upcoming - len(serialized_queue))

        payload = {
            "state": str(snapshot.state),
            "title": track.title if track and track.title else "Nothing Playing",
            "artist": track.artist if track else "",
            "album": track.album if track else "",
            "zone_name": snapshot.zone_name,
            "image_key": image_key if cover_url else None,
            "cover_url": cover_url,
            "seek_position": snapshot.seek_position,
            "length_seconds": track.length_seconds if track else None,
            "show_paused_badge": display_cfg.show_paused_badge,
            "show_zone_name": display_cfg.show_zone_name,
            "show_progress_bar": display_cfg.show_progress_bar,
            "show_queue": display_cfg.show_queue,
            "queue_items": serialized_queue,
            "queue_more_count": queue_more_count,
        }
        web_url = str(publish_web_state(payload))
        if launch_if_inactive:
            ensure_web_display(web_url)
        return True

    def _render_and_cast(
        self, snapshot: ZoneSnapshot, *, launch_if_inactive: bool = True
    ) -> bool:
        with self._cond:
            cast_mode = self._display_config.cast_mode

        if cast_mode == "web":
            try:
                if self._render_and_cast_web(
                    snapshot, launch_if_inactive=launch_if_inactive
                ):
                    return True
            except RoonCastActiveError:
                raise
            except Exception as err:
                LOGGER.warning(
                    "Web/DashCast update failed (%s); falling back to Image (JPEG) mode",
                    err,
                )
        return self._render_and_cast_image(
            snapshot, launch_if_inactive=launch_if_inactive
        )

    def _execute_idle_quit(self, *, report_ready: bool = True) -> None:
        with self._cond:
            self._idle_deadline = None
            was_casting = self._is_casting
            enabled = self._enabled
        if not was_casting:
            return
        try:
            self._cast_target.quit_if_active()
        except Exception as err:
            LOGGER.warning("Error quitting Chromecast after idle timeout: %s", err)
        finally:
            with self._cond:
                self._is_casting = False
                self._last_cast_key = None
        if report_ready and enabled:
            is_configured = getattr(self._cast_target, "is_configured", True)
            if is_configured:
                self._report_status(
                    f"Ready — waiting for playback ({self._target_label()})",
                    is_error=False,
                )
            else:
                self._report_status(
                    "Open Settings to choose a Chromecast device",
                    is_error=False,
                )

    def _handle_snapshot(self, snapshot: ZoneSnapshot) -> None:
        with self._cond:
            if not self._enabled:
                return
            display_cfg = self._display_config
            lifecycle_cfg = self._lifecycle

        state = snapshot.state

        if state == PlaybackState.LOADING:
            LOGGER.debug("Ignoring transient 'loading' state for zone '%s'", snapshot.zone_name)
            return

        if state == PlaybackState.PLAYING:
            if self._is_target_used_by_roon(snapshot):
                self._yield_to_roon_cast()
                return

            upcoming, _ = self._upcoming_for_snapshot(snapshot)
            key = snapshot.visual_key(
                queue_items=upcoming, include_queue=display_cfg.show_queue
            )
            with self._cond:
                self._idle_deadline = None
                already_displayed = self._is_casting and self._last_cast_key == key
            if already_displayed:
                LOGGER.debug("Skipping unchanged playing frame: %s", key.title)
                return

            try:
                self._render_and_cast(snapshot)
            except RoonCastActiveError:
                self._yield_to_roon_cast()
                return
            except Exception as err:
                LOGGER.exception("Failed to render/cast playing frame: %s", err)
                self._report_status(
                    f"Cast error ({self._target_label()}): {err}",
                    is_error=True,
                )
                return

            with self._cond:
                self._is_casting = True
                self._last_cast_key = key
                self._last_playing_snapshot = snapshot

            title = snapshot.track.title if snapshot.track and snapshot.track.title else "Now Playing"
            zone_part = f" ({snapshot.zone_name})" if snapshot.zone_name else ""
            if getattr(self._cast_target, "is_configured", True):
                self._report_status(
                    f"Casting '{title}'{zone_part} → {self._target_label()}",
                    is_error=False,
                )
            else:
                self._report_status(
                    f"Preview only: '{title}'{zone_part} — open Settings to select a Chromecast",
                    is_error=False,
                )
            return

        if state == PlaybackState.PAUSED:
            with self._cond:
                is_casting = self._is_casting
                last_playing = self._last_playing_snapshot
                last_key = self._last_cast_key
                idle_armed = self._idle_deadline is not None

            if not is_casting:
                return

            is_configured = getattr(self._cast_target, "is_configured", True)
            if is_configured and self._is_target_used_by_roon(snapshot):
                self._yield_to_roon_cast()
                return

            is_owned_active = getattr(self._cast_target, "is_owned_app_active", None)
            if is_configured and is_owned_active is False:
                with self._cond:
                    self._is_casting = False
                    self._last_cast_key = None
                    self._idle_deadline = None
                LOGGER.info(
                    "Chromecast '%s' switched away from cover display; skipping paused update",
                    self._target_label(),
                )
                self._report_status(
                    f"Ready — waiting for playback ({self._target_label()})",
                    is_error=False,
                )
                return

            timeout = lifecycle_cfg.idle_timeout_seconds
            if timeout <= 0:
                self._execute_idle_quit()
                return

            # Preserve track info from the last playing snapshot if Roon omitted now_playing.
            effective = snapshot
            if effective.track is None and last_playing is not None:
                effective = ZoneSnapshot(
                    zone_id=effective.zone_id or last_playing.zone_id,
                    zone_name=effective.zone_name or last_playing.zone_name,
                    state=PlaybackState.PAUSED,
                    track=last_playing.track,
                )

            if display_cfg.show_paused_badge or display_cfg.cast_mode == "web":
                upcoming, _ = self._upcoming_for_snapshot(effective)
                key = effective.visual_key(
                    queue_items=upcoming, include_queue=display_cfg.show_queue
                )
                if key != last_key:
                    try:
                        still_active = self._render_and_cast(
                            effective, launch_if_inactive=False
                        )
                        if not still_active:
                            with self._cond:
                                self._is_casting = False
                                self._last_cast_key = None
                                self._idle_deadline = None
                            self._report_status(
                                f"Ready — waiting for playback ({self._target_label()})",
                                is_error=False,
                            )
                            return
                        with self._cond:
                            self._last_cast_key = key
                    except RoonCastActiveError:
                        self._yield_to_roon_cast()
                        return
                    except Exception as err:
                        LOGGER.warning("Failed to update paused state: %s", err)

            if not idle_armed:
                deadline = self._clock() + timeout
                with self._cond:
                    if self._is_casting and self._idle_deadline is None:
                        self._idle_deadline = deadline
                LOGGER.info(
                    "Playback paused; will return Chromecast to ambient screen in %.1fs",
                    timeout,
                )
                title = (
                    effective.track.title
                    if effective.track and effective.track.title
                    else "Playback"
                )
                self._report_status(
                    f"Paused '{title}' — returning to ambient in {timeout:g}s",
                    is_error=False,
                )
            return

        # STOPPED or UNKNOWN
        with self._cond:
            is_casting = self._is_casting
            idle_armed = self._idle_deadline is not None

        if not is_casting:
            return

        timeout = lifecycle_cfg.idle_timeout_seconds
        if timeout <= 0:
            self._execute_idle_quit()
            return

        if not idle_armed:
            deadline = self._clock() + timeout
            with self._cond:
                if self._is_casting and self._idle_deadline is None:
                    self._idle_deadline = deadline
            LOGGER.info(
                "Playback stopped; will return Chromecast to ambient screen in %.1fs",
                timeout,
            )
            self._report_status(
                f"Stopped — returning to ambient in {timeout:g}s",
                is_error=False,
            )

    def _run_loop(self) -> None:
        while True:
            snapshot_to_process: ZoneSnapshot | None = None
            should_idle_quit = False
            force_quit = False

            with self._cond:
                while True:
                    if self._stop_requested:
                        quit_on_stop = self._quit_on_stop
                        break

                    if self._force_quit_requested:
                        self._force_quit_requested = False
                        force_quit = True
                        quit_on_stop = False
                        break

                    now = self._clock()
                    if (
                        self._pending_snapshot is not None
                        and self._pending_deadline is not None
                        and now >= self._pending_deadline
                    ):
                        snapshot_to_process = self._pending_snapshot
                        self._pending_snapshot = None
                        self._pending_deadline = None
                        quit_on_stop = False
                        break

                    if self._idle_deadline is not None and now >= self._idle_deadline:
                        should_idle_quit = True
                        self._idle_deadline = None
                        quit_on_stop = False
                        break

                    deadlines = [
                        d
                        for d in (self._pending_deadline, self._idle_deadline)
                        if d is not None
                    ]
                    if deadlines:
                        wait_s = max(0.0, min(deadlines) - now)
                        self._cond.wait(timeout=wait_s)
                    else:
                        self._cond.wait()

                if self._stop_requested:
                    break

            if force_quit:
                self._execute_idle_quit(report_ready=False)
            elif snapshot_to_process is not None:
                self._handle_snapshot(snapshot_to_process)
            elif should_idle_quit:
                self._execute_idle_quit()

        if quit_on_stop:
            self._execute_idle_quit(report_ready=False)
