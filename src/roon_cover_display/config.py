"""Configuration loading and validation (TOML + environment + CLI overrides)."""

from __future__ import annotations

import ipaddress
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _expand_path(value: Path | str | None) -> Path | None:
    if value is None:
        return None
    return Path(value).expanduser()


class RoonConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    zone_name: str = ""
    core_host: str | None = None
    core_port: int | None = Field(default=None, ge=1, le=65535)
    state_file: Path = Field(
        default=Path("~/.config/roon-cover-display/roon_state.json")
    )
    settings_file: Path = Field(
        default=Path("~/.config/roon-cover-display/settings.json")
    )
    extension_id: str = "com.local.roon_cover_display"
    display_name: str = "Roon Cover Display"
    display_version: str = "0.1.0"
    publisher: str = "Roon Cover Display"
    email: str = "roon-cover-display@localhost"
    website: str = "http://localhost"
    image_fetch_size: int = Field(default=1000, ge=128, le=4096)
    image_fetch_timeout_seconds: float = Field(default=10.0, gt=0.0)

    @field_validator("state_file", "settings_file", mode="before")
    @classmethod
    def _expand_state_file(cls, value: Any) -> Path:
        expanded = _expand_path(value)
        assert expanded is not None
        return expanded

    @property
    def is_auto_zone(self) -> bool:
        return not self.zone_name.strip() or self.zone_name.strip() == "*"

    @property
    def appinfo(self) -> dict[str, str]:
        return {
            "extension_id": self.extension_id,
            "display_name": self.display_name,
            "display_version": self.display_version,
            "publisher": self.publisher,
            "email": self.email,
            "website": self.website,
        }


def _is_ip_address(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip())
        return True
    except ValueError:
        return False


class ChromecastConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    friendly_name: str | None = None
    host: str | None = None
    port: int = Field(default=8009, ge=1, le=65535)
    connect_timeout_seconds: float = Field(default=15.0, gt=0.0)

    @model_validator(mode="after")
    def _accept_ip_in_friendly_name(self) -> ChromecastConfig:
        if self.friendly_name and _is_ip_address(self.friendly_name):
            self.host = self.friendly_name.strip()
            self.friendly_name = None
        return self


class DisplayConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cast_mode: Literal["web", "image"] = "web"
    width: int = Field(default=1920, ge=320, le=7680)
    height: int = Field(default=1080, ge=240, le=4320)
    jpeg_quality: int = Field(default=92, ge=50, le=100)
    show_paused_badge: bool = True
    show_zone_name: bool = True
    show_progress_bar: bool = True
    show_queue: bool = False
    font_bold: Path | None = None
    font_regular: Path | None = None

    @field_validator("font_bold", "font_regular", mode="before")
    @classmethod
    def _expand_font_path(cls, value: Any) -> Path | None:
        if value in (None, ""):
            return None
        return _expand_path(value)


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bind_host: str = "0.0.0.0"
    port: int = Field(default=8765, ge=0, le=65535)
    advertise_host: str | None = None


class LifecycleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idle_timeout_seconds: float = Field(default=60.0, ge=0.0)
    update_debounce_seconds: float = Field(default=0.4, ge=0.0)
    cover_cache_size: int = Field(default=32, ge=1, le=256)


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roon: RoonConfig = Field(default_factory=RoonConfig)
    chromecast: ChromecastConfig = Field(default_factory=ChromecastConfig)
    display: DisplayConfig = Field(default_factory=DisplayConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    lifecycle: LifecycleConfig = Field(default_factory=LifecycleConfig)

    def validate_for_run(self, *, require_chromecast: bool = False) -> None:
        """Ensure required runtime settings are valid for the daemon."""
        if require_chromecast:
            has_cast_name = bool(
                self.chromecast.friendly_name and self.chromecast.friendly_name.strip()
            )
            has_cast_host = bool(self.chromecast.host and self.chromecast.host.strip())
            if not (has_cast_name or has_cast_host):
                raise ValueError(
                    "Missing Chromecast target (set chromecast.friendly_name / chromecast.host, "
                    "ROON_DISPLAY_CHROMECAST_NAME / ROON_DISPLAY_CHROMECAST_HOST, or --chromecast / --chromecast-host)."
                )


_ENV_MAP: dict[str, tuple[str, str]] = {
    "ROON_DISPLAY_ZONE_NAME": ("roon", "zone_name"),
    "ROON_DISPLAY_ROON_HOST": ("roon", "core_host"),
    "ROON_DISPLAY_ROON_PORT": ("roon", "core_port"),
    "ROON_DISPLAY_STATE_FILE": ("roon", "state_file"),
    "ROON_DISPLAY_SETTINGS_FILE": ("roon", "settings_file"),
    "ROON_DISPLAY_CHROMECAST_NAME": ("chromecast", "friendly_name"),
    "ROON_DISPLAY_CHROMECAST_HOST": ("chromecast", "host"),
    "ROON_DISPLAY_CHROMECAST_PORT": ("chromecast", "port"),
    "ROON_DISPLAY_CAST_MODE": ("display", "cast_mode"),
    "ROON_DISPLAY_WIDTH": ("display", "width"),
    "ROON_DISPLAY_HEIGHT": ("display", "height"),
    "ROON_DISPLAY_JPEG_QUALITY": ("display", "jpeg_quality"),
    "ROON_DISPLAY_SHOW_PAUSED_BADGE": ("display", "show_paused_badge"),
    "ROON_DISPLAY_SHOW_ZONE_NAME": ("display", "show_zone_name"),
    "ROON_DISPLAY_SHOW_PROGRESS_BAR": ("display", "show_progress_bar"),
    "ROON_DISPLAY_SHOW_QUEUE": ("display", "show_queue"),
    "ROON_DISPLAY_FONT_BOLD": ("display", "font_bold"),
    "ROON_DISPLAY_FONT_REGULAR": ("display", "font_regular"),
    "ROON_DISPLAY_BIND_HOST": ("server", "bind_host"),
    "ROON_DISPLAY_PORT": ("server", "port"),
    "ROON_DISPLAY_ADVERTISE_HOST": ("server", "advertise_host"),
    "ROON_DISPLAY_IDLE_TIMEOUT": ("lifecycle", "idle_timeout_seconds"),
    "ROON_DISPLAY_DEBOUNCE": ("lifecycle", "update_debounce_seconds"),
}


def _deep_merge(base: dict[str, Any], updates: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in updates.items():
        if value is None:
            continue
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        elif isinstance(value, Mapping):
            merged[key] = _deep_merge({}, value)
        else:
            merged[key] = value
    return merged


def load_config(
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
) -> AppConfig:
    """Load configuration with precedence: defaults < TOML < env vars < CLI overrides."""
    raw: dict[str, Any] = {}

    if config_path is not None:
        resolved = config_path.expanduser()
        if not resolved.is_file():
            raise FileNotFoundError(f"Config file not found: {resolved}")
        with resolved.open("rb") as fh:
            loaded = tomllib.load(fh)
        raw = _deep_merge(raw, loaded)

    environ = os.environ if env is None else env
    env_updates: dict[str, dict[str, Any]] = {}
    for env_key, (section, field_name) in _ENV_MAP.items():
        value = environ.get(env_key)
        if value is not None and value != "":
            env_updates.setdefault(section, {})[field_name] = value
    raw = _deep_merge(raw, env_updates)

    if cli_overrides:
        raw = _deep_merge(raw, cli_overrides)

    return AppConfig.model_validate(raw)
