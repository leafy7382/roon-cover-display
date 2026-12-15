"""Tests for the Typer CLI commands."""

from __future__ import annotations

from pathlib import Path

from PIL import Image
from typer.testing import CliRunner

from roon_cover_display.cli import app

runner = CliRunner()


def test_cli_version_and_help() -> None:
    res_ver = runner.invoke(app, ["--version"])
    assert res_ver.exit_code == 0
    assert "0.1.0" in res_ver.output

    res_help = runner.invoke(app, ["--help"])
    assert res_help.exit_code == 0
    assert "run" in res_help.output
    assert "discover" in res_help.output
    assert "preview" in res_help.output
    assert "service" in res_help.output


def test_cli_service_install_dry_run() -> None:
    res = runner.invoke(app, ["service", "install", "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "roon_cover_display" in res.output


def test_cli_preview_renders_valid_jpeg(tmp_path: Path) -> None:
    cover_path = tmp_path / "cover.png"
    Image.new("RGB", (500, 500), (180, 70, 50)).save(cover_path, format="PNG")
    out_path = tmp_path / "out.jpg"

    res = runner.invoke(
        app,
        [
            "preview",
            "--image",
            str(cover_path),
            "--title",
            "Blue in Green",
            "--artist",
            "Miles Davis",
            "--album",
            "Kind of Blue",
            "--width",
            "1280",
            "--height",
            "720",
            "--output",
            str(out_path),
        ],
    )
    assert res.exit_code == 0, res.output
    assert out_path.is_file()
    with Image.open(out_path) as img:
        assert img.format == "JPEG"
        assert img.size == (1280, 720)


def test_cli_run_rejects_missing_config_file() -> None:
    res = runner.invoke(app, ["run", "--config", "/tmp/nonexistent-roon-config-12345.toml"])
    assert res.exit_code == 2
    assert "Configuration error" in res.output


def test_cli_run_skips_chromecast_connect_when_disabled(
    tmp_path: Path, monkeypatch
) -> None:
    from roon_cover_display import cli as cli_mod
    from roon_cover_display.roon_settings import UiSettings, UiSettingsStore

    settings_file = tmp_path / "settings.json"
    state_file = tmp_path / "roon_state.json"
    UiSettingsStore(settings_file).save(
        UiSettings(enabled=False, chromecast_target="SONY XRM-65X90L")
    )

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'[roon]\nstate_file = "{state_file}"\nsettings_file = "{settings_file}"\n'
        '[server]\nport = 0\n',
        encoding="utf-8",
    )

    connect_called = False
    recorded_statuses: list[tuple[str, bool]] = []

    class _FailIfConnectedCast:
        def __init__(self, config) -> None:
            self._config = config
            self.device_ip = None

        @property
        def is_configured(self) -> bool:
            return bool(self._config.friendly_name or self._config.host)

        @property
        def device_name(self) -> str:
            return self._config.friendly_name or "Unconfigured"

        def connect(self) -> None:
            nonlocal connect_called
            connect_called = True
            raise AssertionError("Should not connect Chromecast when enabled=False")

        def close(self, *, quit_active: bool = False) -> None:
            pass

    class _FakeMonitor:
        def __init__(self, _cfg, *, extension_services=None) -> None:
            self._svc = extension_services

        def connect(self, *, stop_event=None, on_waiting_approval=None) -> None:
            if self._svc is not None:
                recorded_statuses.append(
                    (self._svc._status_message, self._svc._status_is_error)
                )
            if stop_event is not None:
                stop_event.set()

        def list_zones(self):
            return []

        def subscribe(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_mod, "discover_chromecasts", lambda **_kw: [])
    monkeypatch.setattr(cli_mod, "ChromecastDisplay", _FailIfConnectedCast)
    monkeypatch.setattr(cli_mod, "RoonMonitor", _FakeMonitor)

    res = runner.invoke(app, ["run", "--config", str(cfg_path)])
    assert res.exit_code == 0, res.output
    assert connect_called is False
    assert recorded_statuses == [("Casting paused in Settings", False)]
