"""Roon Extension Settings (com.roonlabs.settings:1) & Status (com.roonlabs.status:1) services."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from roon_cover_display.config import AppConfig
from roon_cover_display.models import DiscoveredChromecast, ZoneSnapshot

LOGGER = logging.getLogger(__name__)

CUSTOM_CHROMECAST_VALUE = "__custom__"
NO_CHROMECAST_VALUE = "__none__"
AUTO_ZONE_VALUE = "*"

RESOLUTION_PRESETS: tuple[tuple[str, str], ...] = (
    ("1920x1080", "1080p (1920×1080)"),
    ("3840x2160", "4K (3840×2160)"),
    ("1280x720", "720p (1280×720)"),
    ("1280x800", "Nest Hub Max"),
    ("1024x600", "Nest Hub"),
)


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip())
        return True
    except ValueError:
        return False


def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    return default


@dataclass(frozen=True, slots=True)
class UiSettings:
    """User-configurable settings managed through the Roon Extension Settings UI."""

    enabled: bool = True
    chromecast_target: str = NO_CHROMECAST_VALUE
    chromecast_custom: str = ""
    zone_name: str = AUTO_ZONE_VALUE
    cast_mode: str = "web"
    resolution: str = "1920x1080"
    show_paused_badge: bool = True
    show_zone_name: bool = True
    show_progress_bar: bool = True
    show_queue: bool = False
    idle_timeout_seconds: int = 60

    def to_values_dict(self) -> dict[str, Any]:
        return asdict(self)

    def parsed_resolution(self) -> tuple[int, int]:
        try:
            parts = self.resolution.lower().split("x")
            if len(parts) == 2:
                w, h = int(parts[0]), int(parts[1])
                if 320 <= w <= 7680 and 240 <= h <= 4320:
                    return w, h
        except ValueError:
            pass
        return 1920, 1080

    def resolve_chromecast(
        self, discovered: Sequence[DiscoveredChromecast] = ()
    ) -> tuple[str | None, str | None]:
        """Return (friendly_name, host) for the selected Chromecast target."""
        raw = (
            self.chromecast_custom.strip()
            if self.chromecast_target == CUSTOM_CHROMECAST_VALUE
            else self.chromecast_target.strip()
        )
        if not raw or raw in (NO_CHROMECAST_VALUE, CUSTOM_CHROMECAST_VALUE):
            return None, None

        if _is_ip(raw):
            return None, raw

        # If target matches a discovered Chromecast friendly_name, supply its host as a hint.
        for dev in discovered:
            if dev.friendly_name.lower() == raw.lower():
                return dev.friendly_name, dev.host
        return raw, None

    @classmethod
    def from_app_config(
        cls,
        cfg: AppConfig,
        discovered: Sequence[DiscoveredChromecast] = (),
    ) -> UiSettings:
        """Build UiSettings seeded from an AppConfig."""
        target = NO_CHROMECAST_VALUE
        custom = ""

        friendly = (cfg.chromecast.friendly_name or "").strip()
        host = (cfg.chromecast.host or "").strip()

        if friendly:
            if any(d.friendly_name.lower() == friendly.lower() for d in discovered):
                target = next(
                    d.friendly_name
                    for d in discovered
                    if d.friendly_name.lower() == friendly.lower()
                )
            else:
                target = friendly
        elif host:
            matched = next((d for d in discovered if d.host == host), None)
            if matched is not None:
                target = matched.friendly_name
            else:
                target = CUSTOM_CHROMECAST_VALUE
                custom = host

        zone_name = AUTO_ZONE_VALUE if cfg.roon.is_auto_zone else cfg.roon.zone_name.strip()
        resolution = f"{cfg.display.width}x{cfg.display.height}"

        return cls(
            enabled=True,
            chromecast_target=target,
            chromecast_custom=custom,
            zone_name=zone_name,
            cast_mode=cfg.display.cast_mode,
            resolution=resolution,
            show_paused_badge=cfg.display.show_paused_badge,
            show_zone_name=cfg.display.show_zone_name,
            show_progress_bar=cfg.display.show_progress_bar,
            show_queue=cfg.display.show_queue,
            idle_timeout_seconds=int(round(cfg.lifecycle.idle_timeout_seconds)),
        )


class UiSettingsStore:
    """Atomic JSON persistence for Roon UI extension settings."""

    def __init__(self, path: Path) -> None:
        self._path = path.expanduser()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> UiSettings | None:
        if not self._path.is_file():
            return None
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            raw_cast_mode = str(data.get("cast_mode") or "web").strip().lower()
            cast_mode = raw_cast_mode if raw_cast_mode in ("web", "image") else "web"
            return UiSettings(
                enabled=_parse_bool(data.get("enabled"), True),
                chromecast_target=str(
                    data.get("chromecast_target") or NO_CHROMECAST_VALUE
                ).strip(),
                chromecast_custom=str(data.get("chromecast_custom") or "").strip(),
                zone_name=str(data.get("zone_name") or AUTO_ZONE_VALUE).strip(),
                cast_mode=cast_mode,
                resolution=str(data.get("resolution") or "1920x1080").strip(),
                show_paused_badge=_parse_bool(data.get("show_paused_badge"), True),
                show_zone_name=_parse_bool(data.get("show_zone_name"), True),
                show_progress_bar=_parse_bool(data.get("show_progress_bar"), True),
                show_queue=_parse_bool(data.get("show_queue"), False),
                idle_timeout_seconds=max(
                    0, min(3600, int(data.get("idle_timeout_seconds", 60)))
                ),
            )
        except (OSError, ValueError, TypeError) as err:
            LOGGER.warning("Ignoring unreadable UI settings file %s: %s", self._path, err)
            return None

    def save(self, settings: UiSettings) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(f"{self._path.suffix}.tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(settings.to_values_dict(), fh, indent=2)
                fh.write("\n")
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        os.replace(tmp_path, self._path)


def build_settings_layout(
    raw_values: Mapping[str, Any] | None,
    *,
    zones: Sequence[ZoneSnapshot] = (),
    chromecasts: Sequence[DiscoveredChromecast] = (),
    defaults: UiSettings | None = None,
) -> tuple[dict[str, Any], UiSettings]:
    """Validate incoming values and build a Roon com.roonlabs.settings:1 layout payload."""
    base = defaults or UiSettings()
    incoming = dict(raw_values or {})
    has_error = False

    enabled = _parse_bool(incoming.get("enabled"), base.enabled)
    chromecast_target = str(
        incoming.get("chromecast_target", base.chromecast_target) or NO_CHROMECAST_VALUE
    ).strip()
    chromecast_custom = str(
        incoming.get("chromecast_custom", base.chromecast_custom) or ""
    ).strip()
    zone_name = str(
        incoming.get("zone_name", base.zone_name) or AUTO_ZONE_VALUE
    ).strip()
    raw_cast_mode = str(
        incoming.get("cast_mode", base.cast_mode) or "web"
    ).strip().lower()
    cast_mode = raw_cast_mode if raw_cast_mode in ("web", "image") else "web"
    resolution = str(
        incoming.get("resolution", base.resolution) or "1920x1080"
    ).strip()
    show_paused_badge = _parse_bool(
        incoming.get("show_paused_badge"), base.show_paused_badge
    )
    show_zone_name = _parse_bool(
        incoming.get("show_zone_name"), base.show_zone_name
    )
    show_progress_bar = _parse_bool(
        incoming.get("show_progress_bar"), base.show_progress_bar
    )
    show_queue = _parse_bool(
        incoming.get("show_queue"), base.show_queue
    )

    # Validate idle_timeout_seconds
    raw_idle = incoming.get("idle_timeout_seconds", base.idle_timeout_seconds)
    idle_error: str | None = None
    idle_value_for_ui: Any = raw_idle
    idle_int = base.idle_timeout_seconds
    try:
        if isinstance(raw_idle, bool):
            raise ValueError("bool is not a valid integer")
        idle_int = int(raw_idle)
        idle_value_for_ui = idle_int
        if idle_int < 0 or idle_int > 3600:
            idle_error = "Idle timeout must be between 0 and 3600 seconds."
            has_error = True
    except (ValueError, TypeError):
        idle_error = "Idle timeout must be a whole number of seconds (0–3600)."
        has_error = True

    # Validate custom Chromecast input when selected
    custom_error: str | None = None
    if chromecast_target == CUSTOM_CHROMECAST_VALUE and not chromecast_custom:
        custom_error = "Enter a Chromecast IP address (e.g., 192.168.1.209) or friendly name."
        has_error = True

    # Build Chromecast dropdown choices (concise labels prevent overlap on Roon mobile)
    cast_options: list[dict[str, Any]] = [
        {"title": "Preview Only", "value": NO_CHROMECAST_VALUE}
    ]
    known_cast_values: set[str] = {NO_CHROMECAST_VALUE, CUSTOM_CHROMECAST_VALUE}
    for dev in sorted(chromecasts, key=lambda d: d.friendly_name.lower()):
        if dev.friendly_name not in known_cast_values:
            cast_options.append(
                {
                    "title": dev.friendly_name,
                    "value": dev.friendly_name,
                }
            )
            known_cast_values.add(dev.friendly_name)

    if chromecast_target not in known_cast_values:
        cast_options.append(
            {
                "title": chromecast_target,
                "value": chromecast_target,
            }
        )
        known_cast_values.add(chromecast_target)

    cast_options.append(
        {"title": "Custom IP…", "value": CUSTOM_CHROMECAST_VALUE}
    )

    # Build Roon zone dropdown choices
    zone_options: list[dict[str, Any]] = [
        {
            "title": "Auto (Active)",
            "value": AUTO_ZONE_VALUE,
        }
    ]
    known_zones: set[str] = {AUTO_ZONE_VALUE}
    for z in sorted(zones, key=lambda snap: snap.zone_name.lower()):
        if z.zone_name and z.zone_name not in known_zones:
            zone_options.append({"title": z.zone_name, "value": z.zone_name})
            known_zones.add(z.zone_name)
    if zone_name not in known_zones:
        zone_options.append({"title": f"{zone_name} (offline)", "value": zone_name})

    # Build resolution dropdown choices
    res_options: list[dict[str, Any]] = [
        {"title": label, "value": value} for value, label in RESOLUTION_PRESETS
    ]
    if resolution not in {v for v, _ in RESOLUTION_PRESETS}:
        res_options.append({"title": resolution, "value": resolution})

    # Assemble mobile-friendly Roon settings layout:
    # - Keep primary dropdowns top-level (maximum horizontal width on mobile)
    # - Omit dropdown subtitles (Roon mobile clips rather than wraps them)
    layout: list[dict[str, Any]] = [
        {
            "type": "dropdown",
            "title": "Casting",
            "values": [
                {"title": "Enabled", "value": True},
                {"title": "Paused", "value": False},
            ],
            "setting": "enabled",
        },
        {
            "type": "dropdown",
            "title": "Chromecast",
            "values": cast_options,
            "setting": "chromecast_target",
        },
    ]

    if chromecast_target == CUSTOM_CHROMECAST_VALUE:
        custom_widget: dict[str, Any] = {
            "type": "string",
            "title": "Host / IP",
            "subtitle": "e.g. 192.168.1.209",
            "maxlength": 256,
            "setting": "chromecast_custom",
        }
        if custom_error:
            custom_widget["error"] = custom_error
        layout.append(custom_widget)

    layout.append(
        {
            "type": "dropdown",
            "title": "Zone",
            "values": zone_options,
            "setting": "zone_name",
        }
    )

    idle_widget: dict[str, Any] = {
        "type": "integer",
        "title": "Idle Timeout (s)",
        "subtitle": "Quit after pause (0 = now)",
        "min": 0,
        "max": 3600,
        "setting": "idle_timeout_seconds",
    }
    if idle_error:
        idle_widget["error"] = idle_error

    display_items: list[dict[str, Any]] = [
        {
            "type": "dropdown",
            "title": "Cast Mode",
            "values": [
                {"title": "Web (Smooth)", "value": "web"},
                {"title": "Image (JPEG)", "value": "image"},
            ],
            "setting": "cast_mode",
        },
    ]
    if cast_mode == "image":
        display_items.append(
            {
                "type": "dropdown",
                "title": "Resolution",
                "values": res_options,
                "setting": "resolution",
            }
        )
    else:
        display_items.append(
            {
                "type": "dropdown",
                "title": "Progress Bar",
                "values": [
                    {"title": "Yes", "value": True},
                    {"title": "No", "value": False},
                ],
                "setting": "show_progress_bar",
            }
        )

    display_items.extend(
        [
            {
                "type": "dropdown",
                "title": "Up Next Queue",
                "values": [
                    {"title": "Off", "value": False},
                    {"title": "Inline", "value": True},
                ],
                "setting": "show_queue",
            },
            {
                "type": "dropdown",
                "title": "Paused Badge",
                "values": [
                    {"title": "Yes", "value": True},
                    {"title": "No", "value": False},
                ],
                "setting": "show_paused_badge",
            },
            {
                "type": "dropdown",
                "title": "Zone Name",
                "values": [
                    {"title": "Yes", "value": True},
                    {"title": "No", "value": False},
                ],
                "setting": "show_zone_name",
            },
        ]
    )

    layout.extend(
        [
            {
                "type": "group",
                "title": "Display",
                "items": display_items,
            },
            idle_widget,
        ]
    )

    normalized = UiSettings(
        enabled=enabled,
        chromecast_target=chromecast_target,
        chromecast_custom=chromecast_custom,
        zone_name=zone_name,
        cast_mode=cast_mode,
        resolution=resolution,
        show_paused_badge=show_paused_badge,
        show_zone_name=show_zone_name,
        show_progress_bar=show_progress_bar,
        show_queue=show_queue,
        idle_timeout_seconds=max(0, min(3600, idle_int)),
    )

    ui_values = normalized.to_values_dict()
    ui_values["idle_timeout_seconds"] = idle_value_for_ui

    payload = {
        "values": ui_values,
        "layout": layout,
        "has_error": has_error,
    }
    return payload, normalized


SendContinueFn = Callable[[int, str, dict[str, Any]], None]
SendCompleteFn = Callable[[int, str, dict[str, Any] | None], None]


class RoonExtensionServices:
    """Handles Roon com.roonlabs.settings:1 and com.roonlabs.status:1 MOO requests."""

    def __init__(
        self,
        *,
        initial_settings: UiSettings,
        get_zones: Callable[[], Sequence[ZoneSnapshot]] = lambda: (),
        get_chromecasts: Callable[[], Sequence[DiscoveredChromecast]] = lambda: (),
        on_settings_saved: Callable[[UiSettings], None] | None = None,
        on_settings_opened: Callable[[], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._settings = initial_settings
        self._get_zones = get_zones
        self._get_chromecasts = get_chromecasts
        self._on_settings_saved = on_settings_saved
        self._on_settings_opened = on_settings_opened

        self._send_continue: SendContinueFn | None = None
        self._send_complete: SendCompleteFn | None = None

        self._settings_subs: dict[Any, int] = {}
        self._status_subs: dict[Any, int] = {}
        self._status_message: str = "Starting…"
        self._status_is_error: bool = False

    @property
    def current_settings(self) -> UiSettings:
        with self._lock:
            return self._settings

    def bind_transport(
        self, send_continue: SendContinueFn, send_complete: SendCompleteFn
    ) -> None:
        with self._lock:
            self._send_continue = send_continue
            self._send_complete = send_complete

    def clear_subscriptions(self) -> None:
        with self._lock:
            self._settings_subs.clear()
            self._status_subs.clear()

    def _make_current_layout(
        self, raw_values: Mapping[str, Any] | None = None
    ) -> tuple[dict[str, Any], UiSettings]:
        with self._lock:
            defaults = self._settings
        zones = self._get_zones()
        chromecasts = self._get_chromecasts()
        return build_settings_layout(
            raw_values if raw_values is not None else defaults.to_values_dict(),
            zones=zones,
            chromecasts=chromecasts,
            defaults=defaults,
        )

    def set_status(self, message: str, *, is_error: bool = False) -> None:
        """Update the extension status shown in Roon Settings -> Extensions."""
        with self._lock:
            if message == self._status_message and is_error == self._status_is_error:
                return
            self._status_message = message
            self._status_is_error = is_error
            subs = list(self._status_subs.values())
            send_continue = self._send_continue
        if send_continue is None:
            return
        body = {"message": message, "is_error": is_error}
        for req_id in subs:
            try:
                send_continue(req_id, "Changed", body)
            except Exception as err:
                LOGGER.debug("Failed pushing status update to req %s: %s", req_id, err)

    def push_settings_update(self) -> None:
        """Push the latest layout/values to any open Roon Settings UI dialogs."""
        with self._lock:
            subs = list(self._settings_subs.values())
            send_continue = self._send_continue
        if not subs or send_continue is None:
            return
        layout, _ = self._make_current_layout()
        body = {"settings": layout}
        for req_id in subs:
            try:
                send_continue(req_id, "Changed", body)
            except Exception as err:
                LOGGER.debug("Failed pushing settings update to req %s: %s", req_id, err)

    def handle_settings_request(
        self, method: str, request_id: int, body: Any
    ) -> None:
        """Dispatch an incoming com.roonlabs.settings:1/* MOO request."""
        with self._lock:
            send_continue = self._send_continue
            send_complete = self._send_complete
        if send_continue is None or send_complete is None:
            return

        payload = body if isinstance(body, Mapping) else {}

        if method == "get_settings":
            if self._on_settings_opened is not None:
                self._on_settings_opened()
            layout, _ = self._make_current_layout()
            send_complete(request_id, "Success", {"settings": layout})
            return

        if method == "subscribe_settings":
            sub_key = payload.get("subscription_key")
            if self._on_settings_opened is not None:
                self._on_settings_opened()
            layout, _ = self._make_current_layout()
            with self._lock:
                self._settings_subs[sub_key] = request_id
            send_continue(request_id, "Subscribed", {"settings": layout})
            return

        if method == "unsubscribe_settings":
            sub_key = payload.get("subscription_key")
            with self._lock:
                self._settings_subs.pop(sub_key, None)
            send_complete(request_id, "Unsubscribed", None)
            return

        if method == "save_settings":
            is_dry_run = bool(payload.get("is_dry_run", False))
            incoming_settings = payload.get("settings")
            raw_values = (
                incoming_settings.get("values")
                if isinstance(incoming_settings, Mapping)
                else {}
            )
            layout, parsed = self._make_current_layout(
                raw_values if isinstance(raw_values, Mapping) else {}
            )
            status_name = "NotValid" if layout["has_error"] else "Success"
            send_complete(request_id, status_name, {"settings": layout})

            if not is_dry_run and not layout["has_error"]:
                with self._lock:
                    self._settings = parsed
                    subs = list(self._settings_subs.values())
                for sub_req_id in subs:
                    try:
                        send_continue(sub_req_id, "Changed", {"settings": layout})
                    except Exception as err:
                        LOGGER.debug("Failed pushing saved settings: %s", err)
                if self._on_settings_saved is not None:
                    self._on_settings_saved(parsed)
            return

        send_complete(
            request_id,
            "InvalidRequest",
            {"error": f"Unknown settings method: {method}"},
        )

    def handle_status_request(
        self, method: str, request_id: int, body: Any
    ) -> None:
        """Dispatch an incoming com.roonlabs.status:1/* MOO request."""
        with self._lock:
            send_continue = self._send_continue
            send_complete = self._send_complete
            message = self._status_message
            is_error = self._status_is_error
        if send_continue is None or send_complete is None:
            return

        payload = body if isinstance(body, Mapping) else {}

        if method == "get_status":
            send_complete(
                request_id, "Success", {"message": message, "is_error": is_error}
            )
            return

        if method == "subscribe_status":
            sub_key = payload.get("subscription_key")
            with self._lock:
                self._status_subs[sub_key] = request_id
            send_continue(
                request_id, "Subscribed", {"message": message, "is_error": is_error}
            )
            return

        if method == "unsubscribe_status":
            sub_key = payload.get("subscription_key")
            with self._lock:
                self._status_subs.pop(sub_key, None)
            send_complete(request_id, "Unsubscribed", None)
            return

        send_complete(
            request_id,
            "InvalidRequest",
            {"error": f"Unknown status method: {method}"},
        )
