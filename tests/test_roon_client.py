"""Tests for Roon Core client parsing, state persistence, subscription, and image fetching."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from roon_cover_display.config import RoonConfig
from roon_cover_display.models import PlaybackState, ZoneSnapshot
from roon_cover_display.roon_client import (
    RoonMonitor,
    RoonStateStore,
    SavedRoonState,
    find_zone_by_name,
    parse_zone_snapshot,
    select_active_zone,
)


def test_state_store_roundtrip(tmp_path: Path) -> None:
    store = RoonStateStore(tmp_path / "nested" / "roon_state.json")
    assert store.load() == SavedRoonState()

    saved = SavedRoonState(
        core_id="core-uuid-123",
        host="192.168.1.10",
        port=9330,
        token="secret-token",
    )
    store.save(saved)
    assert store.load() == saved


def test_parse_zone_snapshot_fallback_lines() -> None:
    snap3 = parse_zone_snapshot(
        "z1",
        {
            "display_name": "Living Room",
            "state": "playing",
            "now_playing": {
                "image_key": "img001",
                "three_line": {
                    "line1": "So What",
                    "line2": "Miles Davis",
                    "line3": "Kind of Blue",
                },
            },
        },
    )
    assert snap3.state == PlaybackState.PLAYING
    assert snap3.track is not None
    assert snap3.track.title == "So What"
    assert snap3.track.artist == "Miles Davis"
    assert snap3.track.album == "Kind of Blue"
    assert snap3.track.image_key == "img001"

    snap2 = parse_zone_snapshot(
        "z2",
        {
            "display_name": "Radio",
            "state": "playing",
            "now_playing": {
                "two_line": {"line1": "Jazz FM", "line2": "Live Stream"},
            },
        },
    )
    assert snap2.track is not None
    assert snap2.track.title == "Jazz FM"
    assert snap2.track.artist == "Live Stream"
    assert snap2.track.album == ""


def test_find_zone_by_name_case_insensitive_and_grouped_output() -> None:
    zones = {
        "z1": {
            "display_name": "Living Room + Kitchen",
            "state": "playing",
            "outputs": [
                {"output_id": "o1", "display_name": "Living Room"},
                {"output_id": "o2", "display_name": "Kitchen"},
            ],
            "now_playing": {"one_line": {"line1": "Grouped Track"}},
        },
        "z2": {
            "display_name": "Study DAC",
            "state": "paused",
        },
    }

    assert find_zone_by_name(zones, "study dac") is not None
    grouped = find_zone_by_name(zones, "living room")
    assert grouped is not None
    assert grouped.zone_id == "z1"
    assert grouped.output_names == ("Living Room", "Kitchen")
    assert grouped.track is not None
    assert grouped.track.title == "Grouped Track"


class _FakeDiscovery:
    def __init__(self, servers: list[tuple[str, int]]) -> None:
        self._servers = servers
        self.stopped = False

    def all(self) -> list[tuple[str, int]]:
        return list(self._servers)

    def stop(self) -> None:
        self.stopped = True


class _FakeRoonApi:
    def __init__(
        self,
        appinfo: dict[str, str],
        token: str | None,
        host: str,
        port: int,
        blocking_init: bool = True,
    ) -> None:
        self.appinfo = appinfo
        self.token = token or "newly-issued-token"
        self.host = host
        self.port = port
        self.core_id = "core-abc"
        self.core_name = "Nucleus"
        self.ready = True
        self.stopped = False
        self.zones: dict[str, dict[str, Any]] = {
            "z1": {
                "display_name": "Living Room",
                "state": "playing",
                "now_playing": {
                    "image_key": "cover42",
                    "three_line": {
                        "line1": "All Blues",
                        "line2": "Miles Davis",
                        "line3": "Kind of Blue",
                    },
                },
            }
        }
        self._callbacks: list[tuple[Any, list[str] | None]] = []

    def register_state_callback(
        self, callback: Any, event_filter: list[str] | None = None, id_filter: Any = None
    ) -> None:
        self._callbacks.append((callback, event_filter))

    def emit(self, event: str, changed_ids: list[str]) -> None:
        for cb, ev_filter in self._callbacks:
            if ev_filter is None or event in ev_filter:
                cb(event, changed_ids)

    def get_image(
        self, image_key: str, scale: str = "fit", width: int = 500, height: int = 500
    ) -> str:
        return f"http://{self.host}:{self.port}/api/image/{image_key}?scale={scale}&width={width}&height={height}"

    def stop(self) -> None:
        self.stopped = True


def test_roon_monitor_connect_subscribe_and_fetch_image(tmp_path: Path) -> None:
    fake_discovery = _FakeDiscovery([("192.168.1.10", 9330)])
    created_api: list[_FakeRoonApi] = []

    def _api_factory(*args: Any, **kwargs: Any) -> _FakeRoonApi:
        api = _FakeRoonApi(*args, **kwargs)
        created_api.append(api)
        return api

    def _handler(request: httpx.Request) -> httpx.Response:
        if "cover42" in str(request.url):
            return httpx.Response(200, content=b"JPEG_BYTES")
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    http_client = httpx.Client(transport=transport)

    cfg = RoonConfig(
        zone_name="Living Room",
        state_file=tmp_path / "roon_state.json",
    )
    monitor = RoonMonitor(
        cfg,
        http_client=http_client,
        discovery_factory=lambda _cid: fake_discovery,
        api_factory=_api_factory,
    )
    try:
        monitor.connect()
        assert fake_discovery.stopped is True
        assert monitor.host == "192.168.1.10"
        assert monitor.port == 9330

        # Token persisted automatically
        saved = RoonStateStore(cfg.state_file).load()
        assert saved.token == "newly-issued-token"
        assert saved.core_id == "core-abc"

        received: list[ZoneSnapshot] = []
        seeks: list[tuple[str, int | None, int | None]] = []
        created_api[0].zones["z1"]["now_playing"]["length"] = 562
        monitor.subscribe(
            received.append,
            on_seek=lambda zid, s, l: seeks.append((zid, s, l)),
        )
        assert len(received) == 1
        assert received[0].track is not None
        assert received[0].track.title == "All Blues"
        assert received[0].track.length_seconds == 562

        # Seek-only event should not trigger zone snapshot callback, but does trigger on_seek
        created_api[0].zones["z1"]["seek_position"] = 123
        created_api[0].emit("zones_seek_changed", ["z1"])
        assert len(received) == 1
        assert seeks == [("z1", 123, 562)]

        # Zone change triggers callback
        created_api[0].zones["z1"]["state"] = "paused"
        created_api[0].emit("zones_changed", ["z1"])
        assert len(received) == 2
        assert received[1].state == PlaybackState.PAUSED

        # Zone removed emits STOPPED
        created_api[0].zones.clear()
        created_api[0].emit("zones_changed", [])
        assert len(received) == 3
        assert received[2].state == PlaybackState.STOPPED

        # Image fetching works and gracefully returns None on 404
        assert monitor.fetch_image("cover42") == b"JPEG_BYTES"
        assert monitor.fetch_image("missing") is None
    finally:
        monitor.close()
        http_client.close()


def test_select_active_zone_prefers_playing_and_avoids_flicker() -> None:
    zones: dict[str, dict[str, Any]] = {
        "z1": {
            "display_name": "Kitchen",
            "state": "paused",
            "now_playing": {"one_line": {"line1": "Old Track"}},
        },
        "z2": {
            "display_name": "Living Room",
            "state": "playing",
            "now_playing": {"one_line": {"line1": "Active Track"}},
        },
    }

    picked = select_active_zone(zones)
    assert picked is not None
    assert picked.zone_id == "z2"

    # If Kitchen also starts playing, stay pinned to preferred Living Room (z2)
    zones["z1"]["state"] = "playing"
    still_z2 = select_active_zone(zones, preferred_zone_id="z2", changed_ids=["z1"])
    assert still_z2 is not None
    assert still_z2.zone_id == "z2"

    # If Living Room pauses while Kitchen is playing, switch immediately to Kitchen
    zones["z2"]["state"] = "paused"
    switched = select_active_zone(zones, preferred_zone_id="z2", changed_ids=["z2"])
    assert switched is not None
    assert switched.zone_id == "z1"

    # If Kitchen also pauses, stay on preferred Kitchen (PAUSED) so idle timer runs
    zones["z1"]["state"] = "paused"
    paused = select_active_zone(zones, preferred_zone_id="z1", changed_ids=["z1"])
    assert paused is not None
    assert paused.zone_id == "z1"
    assert paused.state == PlaybackState.PAUSED


def test_roon_monitor_auto_follow_switches_between_zones(tmp_path: Path) -> None:
    fake_discovery = _FakeDiscovery([("192.168.1.10", 9330)])
    created_api: list[_FakeRoonApi] = []

    def _api_factory(*args: Any, **kwargs: Any) -> _FakeRoonApi:
        api = _FakeRoonApi(*args, **kwargs)
        api.zones["z2"] = {
            "display_name": "Office DAC",
            "state": "stopped",
        }
        created_api.append(api)
        return api

    cfg = RoonConfig(zone_name="", state_file=tmp_path / "roon_state.json")
    assert cfg.is_auto_zone is True

    monitor = RoonMonitor(
        cfg,
        discovery_factory=lambda _cid: fake_discovery,
        api_factory=_api_factory,
    )
    try:
        monitor.connect()
        received: list[ZoneSnapshot] = []
        monitor.subscribe(received.append)

        # Starts on Living Room (currently playing)
        assert received[-1].zone_name == "Living Room"
        assert received[-1].state == PlaybackState.PLAYING

        # Living Room stops -> emits STOPPED for Living Room
        created_api[0].zones["z1"]["state"] = "stopped"
        created_api[0].emit("zones_changed", ["z1"])
        assert received[-1].zone_name == "Living Room"
        assert received[-1].state == PlaybackState.STOPPED

        # Office DAC starts playing -> auto-follow switches to Office DAC
        created_api[0].zones["z2"] = {
            "display_name": "Office DAC",
            "state": "playing",
            "now_playing": {
                "three_line": {
                    "line1": "Nardis",
                    "line2": "Bill Evans",
                    "line3": "Explorations",
                }
            },
        }
        created_api[0].emit("zones_changed", ["z2"])
        assert received[-1].zone_name == "Office DAC"
        assert received[-1].state == PlaybackState.PLAYING
        assert received[-1].track is not None
        assert received[-1].track.title == "Nardis"
    finally:
        monitor.close()


def test_build_sood_query_uses_unique_transaction_ids() -> None:
    from roon_cover_display.roon_client import _build_sood_query

    q1 = _build_sood_query()
    q2 = _build_sood_query()
    assert q1.startswith(b"SOOD\x02Q\x10query_service_id\x00$00720724-5143-4a9b-abac-0e50cba674bb\x04_tid\x00$")
    assert len(q1) == len(q2)
    assert q1 != q2


def test_roon_monitor_refreshes_empty_or_partial_initial_zones(tmp_path: Path) -> None:
    fake_discovery = _FakeDiscovery([("192.168.1.26", 9330)])

    class _PartialInitApi(_FakeRoonApi):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            # Simulate roonapi with blocking_init=False having only a seek-change stub
            self._zones: dict[str, dict[str, Any]] = {
                "z1": {"zone_id": "z1", "seek_position": 42}
            }
            self.get_zones_called = False

        @property
        def zones(self) -> dict[str, dict[str, Any]]:
            return self._zones

        @zones.setter
        def zones(self, value: dict[str, dict[str, Any]]) -> None:
            self._zones = value

        def _get_zones(self) -> dict[str, dict[str, Any]]:
            self.get_zones_called = True
            return {
                "z1": {
                    "zone_id": "z1",
                    "display_name": "Pixel 10",
                    "state": "playing",
                    "now_playing": {
                        "image_key": "img99",
                        "three_line": {
                            "line1": "Soul Searchin",
                            "line2": "Chihiro Yamanaka",
                            "line3": "Reminiscence",
                        },
                    },
                }
            }

    created: list[_PartialInitApi] = []

    def _factory(*args: Any, **kwargs: Any) -> _PartialInitApi:
        api = _PartialInitApi(*args, **kwargs)
        created.append(api)
        return api

    cfg = RoonConfig(zone_name="", state_file=tmp_path / "roon_state.json")
    monitor = RoonMonitor(
        cfg,
        discovery_factory=lambda _cid: fake_discovery,
        api_factory=_factory,
    )
    try:
        monitor.connect()
        assert created[0].get_zones_called is True
        snap = monitor.get_target_snapshot()
        assert snap is not None
        assert snap.zone_name == "Pixel 10"
        assert snap.state == PlaybackState.PLAYING
        assert snap.track is not None
        assert snap.track.title == "Soul Searchin"
    finally:
        monitor.close()


def test_apply_queue_message_snapshot_and_incremental_changes() -> None:
    from roon_cover_display.roon_client import apply_queue_message

    initial = apply_queue_message(
        [],
        {
            "items": [
                {
                    "queue_item_id": 10,
                    "length": 310,
                    "image_key": "k1",
                    "three_line": {"line1": "Track A", "line2": "Artist A", "line3": "Album A"},
                },
                {
                    "queue_item_id": 11,
                    "length": 240,
                    "image_key": "k2",
                    "two_line": {"line1": "Track B", "line2": "Artist B"},
                },
            ]
        },
    )
    assert [i.queue_item_id for i in initial] == [10, 11]
    assert initial[0].title == "Track A"
    assert initial[0].length_seconds == 310
    assert initial[1].artist == "Artist B"

    # Remove first item (track started playing) and insert a new track at index 1
    patched = apply_queue_message(
        initial,
        {
            "changes": [
                {"operation": "remove", "index": 0, "count": 1},
                {
                    "operation": "insert",
                    "index": 1,
                    "items": [
                        {
                            "queue_item_id": 12,
                            "length": 400,
                            "image_key": "k3",
                            "three_line": {
                                "line1": "Track C",
                                "line2": "Artist C",
                                "line3": "Album C",
                            },
                        }
                    ],
                },
            ]
        },
    )
    assert [i.queue_item_id for i in patched] == [11, 12]
    assert patched[1].title == "Track C"
    assert patched[1].image_key == "k3"


def test_roon_monitor_resubscribes_queue_after_websocket_reconnect(tmp_path: Path) -> None:
    fake_discovery = _FakeDiscovery([("192.168.1.26", 9330)])

    class _FakeSocket:
        def __init__(self) -> None:
            self.subscribes: list[tuple[str, str, dict[str, Any] | None]] = []
            self.unsubscribes: list[tuple[str, str]] = []

        def subscribe(
            self, service: str, endpoint: str, callback: Any, opt_data: dict[str, Any] | None = None
        ) -> None:
            self.subscribes.append((service, endpoint, opt_data))

        def unsubscribe(self, service: str, endpoint: str) -> None:
            self.unsubscribes.append((service, endpoint))

    class _ReconnectableApi(_FakeRoonApi):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._roonsocket = _FakeSocket()

    created: list[_ReconnectableApi] = []

    def _factory(*args: Any, **kwargs: Any) -> _ReconnectableApi:
        api = _ReconnectableApi(*args, **kwargs)
        created.append(api)
        return api

    cfg = RoonConfig(zone_name="", state_file=tmp_path / "roon_state.json")
    monitor = RoonMonitor(
        cfg,
        discovery_factory=lambda _cid: fake_discovery,
        api_factory=_factory,
    )
    try:
        monitor.connect()
        api = created[0]
        sock1 = api._roonsocket
        monitor.subscribe(lambda _snap: None, on_queue=lambda _zid, _items: None)
        assert len(sock1.subscribes) == 1
        assert sock1.subscribes[0][1] == "queue"
        assert sock1.subscribes[0][2]["zone_or_output_id"] == "z1"

        # Simulate Roon Core restart replacing _roonsocket while the same zone remains active
        sock2 = _FakeSocket()
        api._roonsocket = sock2
        api.emit("zones_changed", ["z1"])

        # Must subscribe queue on the new socket without trying to unsubscribe on it
        assert sock2.unsubscribes == []
        assert len(sock2.subscribes) == 1
        assert sock2.subscribes[0][1] == "queue"
        assert sock2.subscribes[0][2]["zone_or_output_id"] == "z1"
    finally:
        monitor.close()

