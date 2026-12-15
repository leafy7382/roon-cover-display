"""Tests for Chromecast discovery, casting, safe quit guard, and reconnect retry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest

from roon_cover_display.chromecast_client import (
    DASHCAST_APP_ID,
    DEFAULT_MEDIA_RECEIVER_APP_ID,
    PHOTO_METADATA_TYPE,
    ROON_CAST_APP_ID,
    ChromecastDisplay,
    RoonCastActiveError,
    discover_chromecasts,
)
from roon_cover_display.config import ChromecastConfig


@dataclass
class _FakeCastInfo:
    friendly_name: str
    model_name: str
    host: str
    port: int
    uuid: UUID


class _FakeMediaController:
    def __init__(self, fail_first: bool = False) -> None:
        self.fail_first = fail_first
        self.calls: list[dict[str, Any]] = []
        self.blocked = 0

    def play_media(self, url: str, content_type: str, **kwargs: Any) -> None:
        if self.fail_first:
            self.fail_first = False
            raise ConnectionResetError("Chromecast rebooted")
        cb = kwargs.get("callback_function")
        self.calls.append({"url": url, "content_type": content_type, **kwargs})
        if callable(cb):
            cb(True, None)

    def block_until_active(self, timeout: float | None = None) -> None:
        self.blocked += 1


class _FakeCast:
    def __init__(
        self,
        *,
        friendly_name: str = "Living Room TV",
        host: str = "192.168.1.50",
        port: int = 8009,
        app_id: str | None = DEFAULT_MEDIA_RECEIVER_APP_ID,
        fail_first_play: bool = False,
    ) -> None:
        self.cast_info = _FakeCastInfo(
            friendly_name=friendly_name,
            model_name="Chromecast",
            host=host,
            port=port,
            uuid=UUID("12345678-1234-5678-1234-567812345678"),
        )
        self.app_id = app_id
        self.media_controller = _FakeMediaController(fail_first=fail_first_play)
        self.waited = False
        self.started_apps: list[str] = []
        self.handlers: list[Any] = []
        self.quit_calls = 0
        self.disconnected = False

    def register_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    def wait(self, timeout: float | None = None) -> None:
        self.waited = True

    def start_app(self, app_id: str, force_launch: bool = False, timeout: float = 10.0) -> None:
        self.started_apps.append(app_id)
        self.app_id = app_id

    def quit_app(self, timeout: float = 10.0) -> None:
        self.quit_calls += 1
        self.app_id = None

    def disconnect(self, timeout: float | None = None) -> None:
        self.disconnected = True


def test_discover_chromecasts_sorts_and_cleans_up() -> None:
    c1 = _FakeCast(friendly_name="Kitchen Hub", host="192.168.1.60")
    c2 = _FakeCast(friendly_name="Bedroom TV", host="192.168.1.61")
    stopped: list[object] = []
    browser = object()

    devices = discover_chromecasts(
        timeout=2.0,
        get_chromecasts_fn=lambda **_kw: ([c1, c2], browser),
        stop_discovery_fn=stopped.append,
    )

    assert [d.friendly_name for d in devices] == ["Bedroom TV", "Kitchen Hub"]
    assert c1.disconnected and c2.disconnected
    assert stopped == [browser]


def test_connect_by_friendly_name_and_display_image() -> None:
    fake_cast = _FakeCast()
    browser = object()
    stopped: list[object] = []

    display = ChromecastDisplay(
        ChromecastConfig(friendly_name="Living Room TV"),
        get_listed_chromecasts_fn=lambda **_kw: ([fake_cast], browser),
        stop_discovery_fn=stopped.append,
    )
    display.connect()
    assert fake_cast.waited is True
    assert display.device_ip == "192.168.1.50"

    display.display_image("http://192.168.1.20:8765/frame/1-abc.jpg", title="So What")
    assert len(fake_cast.media_controller.calls) == 1
    call = fake_cast.media_controller.calls[0]
    assert call["content_type"] == "image/jpeg"
    assert call["stream_type"] == "NONE"
    assert call["metadata"] == {"metadataType": PHOTO_METADATA_TYPE, "title": "So What"}
    assert fake_cast.media_controller.blocked == 1

    # Safe quit succeeds when DefaultMediaReceiver is active
    assert display.quit_if_active() is True
    assert fake_cast.quit_calls == 1

    display.close()
    assert fake_cast.disconnected is True
    assert stopped == [browser]


def test_quit_if_active_does_not_interrupt_other_apps() -> None:
    fake_cast = _FakeCast(app_id="233637DE")  # YouTube
    display = ChromecastDisplay(
        ChromecastConfig(host="192.168.1.50"),
        get_chromecast_from_host_fn=lambda _host, **_kw: fake_cast,
    )
    display.connect()
    assert display.quit_if_active() is False
    assert fake_cast.quit_calls == 0
    display.close()


def test_display_image_reconnects_and_retries_once_on_error() -> None:
    casts = [
        _FakeCast(fail_first_play=True),
        _FakeCast(fail_first_play=False),
    ]
    calls = 0

    def _from_host(_host: Any, **_kw: Any) -> _FakeCast:
        nonlocal calls
        cast = casts[calls]
        calls += 1
        return cast

    display = ChromecastDisplay(
        ChromecastConfig(host="192.168.1.50"),
        get_chromecast_from_host_fn=_from_host,
    )
    display.connect()
    display.display_image("http://192.168.1.20:8765/frame/1.jpg", title="Retry Track")

    assert calls == 2
    assert casts[0].disconnected is True
    assert len(casts[1].media_controller.calls) == 1
    display.close()


def test_connect_raises_when_friendly_name_not_found() -> None:
    stopped: list[object] = []
    browser = object()
    display = ChromecastDisplay(
        ChromecastConfig(friendly_name="Nonexistent TV"),
        get_listed_chromecasts_fn=lambda **_kw: ([], browser),
        stop_discovery_fn=stopped.append,
    )
    with pytest.raises(RuntimeError, match="Nonexistent TV"):
        display.connect()
    assert stopped == [browser]


def test_display_image_switches_away_from_other_media_app_like_spotify() -> None:
    fake_cast = _FakeCast(app_id="CAD366A1")  # Spotify also supports media namespace
    display = ChromecastDisplay(
        ChromecastConfig(host="192.168.1.209"),
        get_chromecast_from_host_fn=lambda _host, **_kw: fake_cast,
    )
    display.connect()

    display.display_image("http://192.168.1.26:8765/frame/1.jpg", title="So What")
    assert fake_cast.started_apps == [DEFAULT_MEDIA_RECEIVER_APP_ID]
    assert fake_cast.app_id == DEFAULT_MEDIA_RECEIVER_APP_ID
    assert len(fake_cast.media_controller.calls) == 1

    # Second image does not relaunch DefaultMediaReceiver since it is already active
    display.display_image("http://192.168.1.26:8765/frame/2.jpg", title="Blue in Green")
    assert fake_cast.started_apps == [DEFAULT_MEDIA_RECEIVER_APP_ID]
    assert len(fake_cast.media_controller.calls) == 2
    display.close()


def test_reconfigure_switches_chromecast_and_supports_preview_only() -> None:
    cast_a = _FakeCast(friendly_name="TV A", host="192.168.1.209")
    cast_b = _FakeCast(friendly_name="TV B", host="192.168.1.210")
    by_ip = {"192.168.1.209": cast_a, "192.168.1.210": cast_b}

    display = ChromecastDisplay(
        ChromecastConfig(host="192.168.1.209"),
        get_chromecast_from_host_fn=lambda host_tuple, **_kw: by_ip[host_tuple[0]],
    )
    display.connect()
    assert display.device_ip == "192.168.1.209"

    # Switch to TV B -> quits DefaultMediaReceiver on TV A and connects TV B
    display.reconfigure(ChromecastConfig(host="192.168.1.210"))
    assert cast_a.quit_calls == 1
    assert cast_a.disconnected is True
    assert cast_b.waited is True
    assert display.device_ip == "192.168.1.210"

    # Switch to preview-only (no Chromecast) -> quits TV B, display_image becomes safe no-op
    display.reconfigure(ChromecastConfig())
    assert cast_b.quit_calls == 1
    assert display.is_configured is False
    display.display_image("http://192.168.1.26:8765/frame/3.jpg", title="Preview Only")
    display.close()


def test_ensure_web_display_launches_dashcast_once_and_quits_safely(monkeypatch) -> None:
    from roon_cover_display import chromecast_client

    fake_cast = _FakeCast(app_id=None)
    load_calls: list[tuple[str, bool]] = []

    class _FakeDashCastController:
        def load_url(self, url: str, *, force: bool = False, **_kw: Any) -> None:
            load_calls.append((url, force))
            fake_cast.app_id = DASHCAST_APP_ID

    monkeypatch.setattr(chromecast_client, "DashCastController", _FakeDashCastController)

    display = ChromecastDisplay(
        ChromecastConfig(host="192.168.1.209"),
        get_chromecast_from_host_fn=lambda _h, **_kw: fake_cast,
    )
    display.connect()

    # First call launches DashCast with force=True
    display.ensure_web_display("http://192.168.1.26:8765/")
    assert load_calls == [("http://192.168.1.26:8765/", True)]
    assert fake_cast.app_id == DASHCAST_APP_ID

    # Second call with same URL while DashCast is active is a zero-traffic no-op
    display.ensure_web_display("http://192.168.1.26:8765/")
    assert len(load_calls) == 1

    # Idle quit cleanly exits DashCast (owned app)
    assert display.quit_if_active() is True
    assert fake_cast.quit_calls == 1
    display.close()


def test_ensure_web_display_force_relaunches_stale_dashcast_session(monkeypatch) -> None:
    from roon_cover_display import chromecast_client

    # Simulate daemon restart while TV still has an old navigated DashCast session open
    fake_cast = _FakeCast(app_id=DASHCAST_APP_ID)
    load_calls: list[tuple[str, bool]] = []

    class _FakeDashCastController:
        def load_url(self, url: str, *, force: bool = False, **_kw: Any) -> None:
            load_calls.append((url, force))

    monkeypatch.setattr(chromecast_client, "DashCastController", _FakeDashCastController)

    display = ChromecastDisplay(
        ChromecastConfig(host="192.168.1.209"),
        get_chromecast_from_host_fn=lambda _h, **_kw: fake_cast,
    )
    display.connect()
    display.ensure_web_display("http://192.168.1.26:8765/")

    assert fake_cast.started_apps == [DASHCAST_APP_ID]
    assert load_calls == [("http://192.168.1.26:8765/", True)]
    display.close()


def test_display_image_and_web_yield_when_roon_cast_app_active(monkeypatch) -> None:
    from roon_cover_display import chromecast_client

    fake_cast = _FakeCast(app_id=ROON_CAST_APP_ID)
    connect_calls = 0
    load_calls: list[str] = []

    class _FakeDashCastController:
        def load_url(self, url: str, **_kw: Any) -> None:
            load_calls.append(url)

    monkeypatch.setattr(chromecast_client, "DashCastController", _FakeDashCastController)

    def _from_host(_h: Any, **_kw: Any) -> _FakeCast:
        nonlocal connect_calls
        connect_calls += 1
        return fake_cast

    display = ChromecastDisplay(
        ChromecastConfig(host="192.168.1.209"),
        get_chromecast_from_host_fn=_from_host,
    )
    display.connect()
    assert display.is_roon_app_active is True
    assert display.is_owned_app_active is False

    with pytest.raises(RoonCastActiveError):
        display.display_image("http://192.168.1.26:8765/frame/1.jpg", title="So What")
    with pytest.raises(RoonCastActiveError):
        display.ensure_web_display("http://192.168.1.26:8765/")

    assert connect_calls == 1  # never reconnected/retried
    assert fake_cast.started_apps == []
    assert fake_cast.media_controller.calls == []
    assert load_calls == []
    display.close()


def test_update_image_if_active_never_launches_or_hijacks_other_apps() -> None:
    fake_cast = _FakeCast(app_id=DEFAULT_MEDIA_RECEIVER_APP_ID)
    display = ChromecastDisplay(
        ChromecastConfig(host="192.168.1.209"),
        get_chromecast_from_host_fn=lambda _h, **_kw: fake_cast,
    )
    display.connect()
    assert display.is_owned_app_active is True
    assert display.update_image_if_active("http://192.168.1.26:8765/frame/1.jpg", "Paused") is True
    assert len(fake_cast.media_controller.calls) == 1
    assert fake_cast.started_apps == []

    # Simulate TV transitioning to ambient (None) or Roon Cast app -> passive update skips cleanly
    for app_id in (None, ROON_CAST_APP_ID, "233637DE"):
        fake_cast.app_id = app_id
        assert display.update_image_if_active("http://192.168.1.26:8765/frame/2.jpg", "Paused") is False

    assert len(fake_cast.media_controller.calls) == 1
    assert fake_cast.started_apps == []
    display.close()


def test_reconfigure_connect_false_skips_connection_until_reenabled() -> None:
    fake_cast = _FakeCast(friendly_name="SONY XRM-65X90L", host="192.168.1.209")
    connect_calls = 0

    def _from_host(_h: Any, **_kw: Any) -> _FakeCast:
        nonlocal connect_calls
        connect_calls += 1
        return fake_cast

    cfg = ChromecastConfig(host="192.168.1.209")
    display = ChromecastDisplay(cfg, get_chromecast_from_host_fn=_from_host)

    # Disabled reconfigure while disconnected does not attempt a network connection
    display.reconfigure(cfg, connect=False)
    assert connect_calls == 0

    # Enabling later connects to the same config
    display.reconfigure(cfg, connect=True)
    assert connect_calls == 1
    assert display.active_app_id == DEFAULT_MEDIA_RECEIVER_APP_ID

    # Disabling while connected quits owned session and disconnects without reconnecting
    display.reconfigure(cfg, connect=False)
    assert fake_cast.quit_calls == 1
    assert fake_cast.disconnected is True
    assert connect_calls == 1
    display.close()
