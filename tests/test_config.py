"""Tests for configuration loading, precedence, and validation."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from roon_cover_display.config import AppConfig, load_config


def test_defaults_and_validate_for_run_allows_roon_ui_config() -> None:
    cfg = AppConfig()
    assert cfg.display.width == 1920
    assert cfg.display.height == 1080
    assert cfg.lifecycle.idle_timeout_seconds == 60.0
    assert cfg.server.port == 8765
    assert cfg.roon.is_auto_zone is True

    # Chromecast can be chosen inside the Roon Extension Settings UI at runtime
    cfg.validate_for_run()

    with pytest.raises(ValueError, match="Missing Chromecast target"):
        cfg.validate_for_run(require_chromecast=True)


def test_auto_zone_allows_running_without_zone_name() -> None:
    cfg_empty = load_config(env={"ROON_DISPLAY_CHROMECAST_NAME": "Living Room TV"})
    cfg_empty.validate_for_run()
    assert cfg_empty.roon.is_auto_zone is True

    cfg_star = load_config(
        env={
            "ROON_DISPLAY_ZONE_NAME": "*",
            "ROON_DISPLAY_CHROMECAST_HOST": "192.168.1.50",
        }
    )
    cfg_star.validate_for_run()
    assert cfg_star.roon.is_auto_zone is True

    cfg_pinned = load_config(
        env={
            "ROON_DISPLAY_ZONE_NAME": "Study",
            "ROON_DISPLAY_CHROMECAST_HOST": "192.168.1.50",
        }
    )
    assert cfg_pinned.roon.is_auto_zone is False


def test_toml_env_cli_precedence(tmp_path: Path) -> None:
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(
        """
[roon]
zone_name = "Office"
core_host = "192.168.1.10"
core_port = 9330

[chromecast]
friendly_name = "Office Display"

[display]
width = 1280
height = 720

[lifecycle]
idle_timeout_seconds = 90
""",
        encoding="utf-8",
    )

    env = {
        "ROON_DISPLAY_ZONE_NAME": "Living Room",
        "ROON_DISPLAY_IDLE_TIMEOUT": "45",
        "ROON_DISPLAY_SHOW_PAUSED_BADGE": "false",
    }
    cli = {
        "roon": {"zone_name": "Studio", "core_host": None},
        "chromecast": {"host": "192.168.1.55"},
    }

    cfg = load_config(toml_file, env=env, cli_overrides=cli)
    cfg.validate_for_run()

    # CLI overrides env and TOML; None in CLI does not clobber TOML
    assert cfg.roon.zone_name == "Studio"
    assert cfg.roon.core_host == "192.168.1.10"
    assert cfg.roon.core_port == 9330
    assert cfg.chromecast.friendly_name == "Office Display"
    assert cfg.chromecast.host == "192.168.1.55"
    assert cfg.display.width == 1280
    assert cfg.display.height == 720
    assert cfg.display.show_paused_badge is False
    assert cfg.lifecycle.idle_timeout_seconds == 45.0


def test_missing_config_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "does_not_exist.toml")


def test_validate_accepts_direct_chromecast_host_without_name() -> None:
    cfg = load_config(
        env={
            "ROON_DISPLAY_ZONE_NAME": "Study",
            "ROON_DISPLAY_CHROMECAST_HOST": "192.168.1.88",
        }
    )
    cfg.validate_for_run()
    assert cfg.chromecast.friendly_name is None
    assert cfg.chromecast.host == "192.168.1.88"


def test_ip_passed_as_chromecast_friendly_name_promotes_to_host() -> None:
    cfg = load_config(
        cli_overrides={"chromecast": {"friendly_name": "192.168.1.209"}}
    )
    cfg.validate_for_run()
    assert cfg.chromecast.friendly_name is None
    assert cfg.chromecast.host == "192.168.1.209"


def test_invalid_dimensions_rejected() -> None:
    with pytest.raises(ValidationError):
        load_config(env={"ROON_DISPLAY_WIDTH": "100"})
