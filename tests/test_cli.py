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
