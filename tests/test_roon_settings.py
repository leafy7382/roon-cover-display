"""Tests for Roon Extension Settings (com.roonlabs.settings:1) and Status (com.roonlabs.status:1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from roon_cover_display.config import AppConfig, ChromecastConfig, RoonConfig
from roon_cover_display.models import (
    DiscoveredChromecast,
    PlaybackState,
    ZoneSnapshot,
)
from roon_cover_display.roon_client import _ExtensionRoonWebSocket
from roon_cover_display.roon_settings import (
    AUTO_ZONE_VALUE,
    CUSTOM_CHROMECAST_VALUE,
    NO_CHROMECAST_VALUE,
    RoonExtensionServices,
    UiSettings,
    UiSettingsStore,
    build_settings_layout,
)


def _sample_chromecasts() -> list[DiscoveredChromecast]:
    return [
        DiscoveredChromecast(
            friendly_name="SONY XRM-65X90L",
            model_name="BRAVIA 4K VH22",
            host="192.168.1.209",
            port=8009,
            uuid="88bc6447-304e-1cbd-40d8-8b59e45dc4d3",
        ),
        DiscoveredChromecast(
            friendly_name="Mini Speaker",
            model_name="Google Home Mini",
            host="192.168.1.192",
            port=8009,
            uuid="d7be47c6-ba2a-3fbd-88a7-47f3c58ad47f",
        ),
    ]


def _sample_zones() -> list[ZoneSnapshot]:
    return [
        ZoneSnapshot(zone_id="z1", zone_name="Pixel 10", state=PlaybackState.PLAYING),
        ZoneSnapshot(zone_id="z2", zone_name="書斎 DAC", state=PlaybackState.PAUSED),
    ]


def test_ui_settings_store_roundtrip(tmp_path: Path) -> None:
    store = UiSettingsStore(tmp_path / "settings.json")
    assert store.load() is None

    saved = UiSettings(
        enabled=False,
        chromecast_target="SONY XRM-65X90L",
        chromecast_custom="",
        zone_name="Pixel 10",
        resolution="3840x2160",
        show_paused_badge=False,
        show_zone_name=True,
        idle_timeout_seconds=120,
    )
    store.save(saved)
    assert store.load() == saved


def test_ui_settings_from_app_config_and_resolution() -> None:
    casts = _sample_chromecasts()

    # IP matching discovered Sony TV pre-selects its friendly name
    cfg_ip = AppConfig(
        roon=RoonConfig(zone_name=""),
        chromecast=ChromecastConfig(host="192.168.1.209"),
    )
    ui = UiSettings.from_app_config(cfg_ip, casts)
    assert ui.chromecast_target == "SONY XRM-65X90L"
    assert ui.zone_name == AUTO_ZONE_VALUE
    assert ui.resolve_chromecast(casts) == ("SONY XRM-65X90L", "192.168.1.209")

    # Unknown IP becomes custom Chromecast target
    cfg_unknown = AppConfig(chromecast=ChromecastConfig(host="10.0.0.50"))
    ui_custom = UiSettings.from_app_config(cfg_unknown, casts)
    assert ui_custom.chromecast_target == CUSTOM_CHROMECAST_VALUE
    assert ui_custom.chromecast_custom == "10.0.0.50"
    assert ui_custom.resolve_chromecast(casts) == (None, "10.0.0.50")

    # Disabled Chromecast resolves to (None, None)
    assert UiSettings(chromecast_target=NO_CHROMECAST_VALUE).resolve_chromecast(casts) == (
        None,
        None,
    )


def _flatten_widgets(layout: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    widgets: dict[str, dict[str, Any]] = {}
    for item in layout:
        if item.get("type") == "group":
            for child in item.get("items", []):
                if "setting" in child:
                    widgets[child["setting"]] = child
        elif "setting" in item:
            widgets[item["setting"]] = item
    return widgets


def test_build_settings_layout_validation_and_dynamic_widgets() -> None:
    casts = _sample_chromecasts()
    zones = _sample_zones()

    # Normal selection: no custom input box shown, no error, and no dropdown subtitles (mobile-safe)
    layout, parsed = build_settings_layout(
        {
            "enabled": True,
            "chromecast_target": "SONY XRM-65X90L",
            "zone_name": "*",
            "cast_mode": "web",
            "resolution": "1920x1080",
            "show_paused_badge": True,
            "show_zone_name": True,
            "show_progress_bar": True,
            "idle_timeout_seconds": 45,
        },
        zones=zones,
        chromecasts=casts,
    )
    assert layout["has_error"] is False
    assert parsed.idle_timeout_seconds == 45
    assert parsed.cast_mode == "web"
    widgets = _flatten_widgets(layout["layout"])
    assert "chromecast_target" in widgets
    assert "chromecast_custom" not in widgets
    assert "zone_name" in widgets
    assert "cast_mode" in widgets
    assert "show_progress_bar" in widgets
    assert "show_queue" in widgets
    assert "resolution" not in widgets
    for w in widgets.values():
        if w["type"] == "dropdown":
            assert "subtitle" not in w

    # Switching to image mode reveals resolution and hides progress bar
    img_layout, img_parsed = build_settings_layout(
        {"cast_mode": "image", "resolution": "3840x2160"},
        zones=zones,
        chromecasts=casts,
    )
    assert img_parsed.cast_mode == "image"
    img_widgets = _flatten_widgets(img_layout["layout"])
    assert "resolution" in img_widgets
    assert "show_progress_bar" not in img_widgets

    # Selecting custom Chromecast without value triggers validation error & reveals field
    bad_layout, _ = build_settings_layout(
        {
            "chromecast_target": CUSTOM_CHROMECAST_VALUE,
            "chromecast_custom": "",
            "idle_timeout_seconds": 9999,
        },
        zones=zones,
        chromecasts=casts,
    )
    assert bad_layout["has_error"] is True
    bad_widgets = _flatten_widgets(bad_layout["layout"])
    assert "chromecast_custom" in bad_widgets
    assert "error" in bad_widgets["chromecast_custom"]
    assert "error" in bad_widgets["idle_timeout_seconds"]


def test_roon_extension_services_settings_and_status_protocol() -> None:
    continues: list[tuple[int, str, dict[str, Any]]] = []
    completes: list[tuple[int, str, dict[str, Any] | None]] = []
    saved_events: list[UiSettings] = []
    opened_count = 0

    def _on_opened() -> None:
        nonlocal opened_count
        opened_count += 1

    svc = RoonExtensionServices(
        initial_settings=UiSettings(chromecast_target="SONY XRM-65X90L"),
        get_zones=_sample_zones,
        get_chromecasts=_sample_chromecasts,
        on_settings_saved=saved_events.append,
        on_settings_opened=_on_opened,
    )
    svc.bind_transport(
        lambda req_id, name, body: continues.append((req_id, name, body)),
        lambda req_id, name, body: completes.append((req_id, name, body)),
    )

    # Subscribe to settings
    svc.handle_settings_request("subscribe_settings", 101, {"subscription_key": "s1"})
    assert opened_count == 1
    assert continues[-1][0] == 101
    assert continues[-1][1] == "Subscribed"
    assert continues[-1][2]["settings"]["values"]["chromecast_target"] == "SONY XRM-65X90L"

    # Dry-run invalid save returns NotValid and does not persist
    svc.handle_settings_request(
        "save_settings",
        102,
        {
            "is_dry_run": True,
            "settings": {"values": {"idle_timeout_seconds": -5}},
        },
    )
    assert completes[-1][0] == 102
    assert completes[-1][1] == "NotValid"
    assert completes[-1][2]["settings"]["has_error"] is True
    assert saved_events == []

    # Dry-run valid save returns Success but does not persist
    svc.handle_settings_request(
        "save_settings",
        103,
        {
            "is_dry_run": True,
            "settings": {"values": {"idle_timeout_seconds": 30, "zone_name": "Pixel 10"}},
        },
    )
    assert completes[-1][1] == "Success"
    assert saved_events == []

    # Real save commits, notifies subscribers, and fires callback
    svc.handle_settings_request(
        "save_settings",
        104,
        {
            "is_dry_run": False,
            "settings": {
                "values": {
                    "enabled": True,
                    "chromecast_target": "Mini Speaker",
                    "zone_name": "Pixel 10",
                    "resolution": "1280x720",
                    "show_paused_badge": False,
                    "show_zone_name": False,
                    "idle_timeout_seconds": 30,
                }
            },
        },
    )
    assert completes[-1][1] == "Success"
    assert len(saved_events) == 1
    assert saved_events[0].chromecast_target == "Mini Speaker"
    assert saved_events[0].zone_name == "Pixel 10"
    assert saved_events[0].parsed_resolution() == (1280, 720)
    assert continues[-1] == (101, "Changed", completes[-1][2])

    # Unsubscribe settings
    svc.handle_settings_request("unsubscribe_settings", 105, {"subscription_key": "s1"})
    assert completes[-1] == (105, "Unsubscribed", None)

    # Status service subscribe -> set_status -> get_status -> unsubscribe
    svc.handle_status_request("subscribe_status", 201, {"subscription_key": "st1"})
    assert continues[-1][0] == 201
    assert continues[-1][1] == "Subscribed"

    svc.set_status("Casting 'So What' → SONY XRM-65X90L", is_error=False)
    assert continues[-1] == (
        201,
        "Changed",
        {"message": "Casting 'So What' → SONY XRM-65X90L", "is_error": False},
    )
    # Identical consecutive status update is deduplicated (no redundant MOO frame)
    count_before = len(continues)
    svc.set_status("Casting 'So What' → SONY XRM-65X90L", is_error=False)
    assert len(continues) == count_before

    svc.handle_status_request("get_status", 202, {})
    assert completes[-1] == (
        202,
        "Success",
        {"message": "Casting 'So What' → SONY XRM-65X90L", "is_error": False},
    )

    svc.handle_status_request("unsubscribe_status", 203, {"subscription_key": "st1"})
    assert completes[-1] == (203, "Unsubscribed", None)


def test_extension_websocket_utf8_moo_framing_and_dispatch() -> None:
    sent_frames: list[bytes] = []

    class _FakeRawSocket:
        def send(self, data: bytes, opcode: int) -> None:
            assert opcode == 0x2
            sent_frames.append(data)

    svc = RoonExtensionServices(
        initial_settings=UiSettings(zone_name="書斎 DAC"),
        get_zones=_sample_zones,
        get_chromecasts=_sample_chromecasts,
    )
    ws = _ExtensionRoonWebSocket("ws://127.0.0.1:9330/api", extension_services=svc)
    ws._socket = _FakeRawSocket()
    ws.connected = True

    # Simulate incoming MOO request from Roon Core for get_settings
    incoming = (
        b"MOO/1 REQUEST com.roonlabs.settings:1/get_settings\n"
        b"Request-Id: 7\n\n"
    )
    ws.on_message(ws._socket, incoming)

    assert len(sent_frames) == 1
    header_bytes, body_bytes = sent_frames[0].split(b"\n\n", 1)
    header_text = header_bytes.decode("utf-8")
    assert "MOO/1 COMPLETE Success" in header_text
    assert "Request-Id: 7" in header_text
    # Crucial: Content-Length must equal exact UTF-8 byte length (not char count!)
    assert f"Content-Length: {len(body_bytes)}" in header_text
    parsed_body = json.loads(body_bytes.decode("utf-8"))
    assert parsed_body["settings"]["values"]["zone_name"] == "書斎 DAC"


def test_extension_websocket_ignores_empty_frames_without_crashing(caplog) -> None:
    ws = _ExtensionRoonWebSocket("ws://127.0.0.1:9330/api", extension_services=None)
    fake_app = object()

    with caplog.at_level("ERROR"):
        ws.on_message(fake_app, b"")
        ws.on_message(fake_app, "")
        ws.on_message(fake_app, None)

    assert caplog.records == []
