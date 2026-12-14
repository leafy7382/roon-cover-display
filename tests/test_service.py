"""Tests for Linux systemd and macOS launchd background service management."""

from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path

import pytest

from roon_cover_display.service import (
    LAUNCHD_LABEL,
    SYSTEMD_UNIT_NAME,
    install_service,
    render_launchd_plist,
    render_systemd_unit,
    service_status,
    uninstall_service,
)


def _fake_runner(calls: list[list[str]], stdout: str = "active (running)\n"):
    def _run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    return _run


def test_render_systemd_unit_with_and_without_config(tmp_path: Path) -> None:
    cfg = tmp_path / "my config.toml"
    unit = render_systemd_unit("/opt/venv/bin/python", config_path=cfg, working_dir=tmp_path)
    assert "[Unit]" in unit
    assert "[Service]" in unit
    assert "[Install]" in unit
    assert "ExecStart=/opt/venv/bin/python -m roon_cover_display run --config " in unit
    assert "'my config.toml'" in unit or "my config.toml" in unit


def test_render_launchd_plist_is_valid_xml(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    log = tmp_path / "roon.log"
    raw = render_launchd_plist("/usr/local/bin/python3", config_path=cfg, log_path=log)
    parsed = plistlib.loads(raw)
    assert parsed["Label"] == LAUNCHD_LABEL
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}
    assert parsed["ProgramArguments"] == [
        "/usr/local/bin/python3",
        "-m",
        "roon_cover_display",
        "run",
        "--config",
        str(cfg.resolve()),
    ]
    assert parsed["StandardOutPath"] == str(log)


def test_linux_install_status_and_uninstall(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    runner = _fake_runner(calls)

    # Dry run does not write file or execute systemctl
    dry = install_service(platform="linux", home=tmp_path, dry_run=True, run_cmd=runner)
    assert not dry.service_file.exists()
    assert calls == []

    # Real install writes unit and invokes systemctl daemon-reload + enable --now
    res = install_service(
        platform="linux",
        home=tmp_path,
        python_executable="/usr/bin/python3",
        run_cmd=runner,
    )
    assert res.service_file == tmp_path / ".config" / "systemd" / "user" / SYSTEMD_UNIT_NAME
    assert res.service_file.is_file()
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT_NAME],
    ]

    # Status reports installed
    st = service_status(platform="linux", home=tmp_path, run_cmd=runner)
    assert "installed" in st.message
    assert "active (running)" in st.message

    # Uninstall disables service and removes unit file
    calls.clear()
    uninstall_service(platform="linux", home=tmp_path, run_cmd=runner)
    assert not res.service_file.exists()
    assert calls == [
        ["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT_NAME],
        ["systemctl", "--user", "daemon-reload"],
    ]


def test_macos_install_and_uninstall(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    runner = _fake_runner(calls)

    res = install_service(
        platform="darwin",
        home=tmp_path,
        python_executable="/opt/homebrew/bin/python3",
        run_cmd=runner,
    )
    expected = tmp_path / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    assert res.service_file == expected
    assert expected.is_file()
    parsed = plistlib.loads(expected.read_bytes())
    assert parsed["Label"] == LAUNCHD_LABEL
    assert calls[0][:2] == ["launchctl", "bootout"]
    assert calls[1][:2] == ["launchctl", "bootstrap"]
    assert calls[1][3] == str(expected)

    calls.clear()
    uninstall_service(platform="darwin", home=tmp_path, run_cmd=runner)
    assert not expected.exists()
    assert calls[0][:2] == ["launchctl", "bootout"]


def test_unsupported_platform_raises() -> None:
    with pytest.raises(RuntimeError, match="Linux and macOS"):
        install_service(platform="win32", dry_run=True)
