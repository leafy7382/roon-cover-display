"""Cross-platform user background service installer (Linux systemd & macOS launchd)."""

from __future__ import annotations

import os
import plistlib
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SYSTEMD_UNIT_NAME = "roon-cover-display.service"
LAUNCHD_LABEL = "com.local.roon-cover-display"

RunCmdFn = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True)
class ServiceResult:
    """Outcome of a service install, uninstall, or status check."""

    platform: str
    service_file: Path
    content: str
    commands: tuple[list[str], ...]
    message: str


def _detect_platform(override: str | None = None) -> str:
    raw = (override or sys.platform).lower()
    if raw.startswith("linux"):
        return "linux"
    if raw == "darwin":
        return "darwin"
    raise RuntimeError(
        f"Automatic background service management is supported on Linux and macOS (got {raw!r})."
    )


def _build_program_args(
    python_executable: str, config_path: Path | None = None
) -> list[str]:
    args = [python_executable, "-m", "roon_cover_display", "run"]
    if config_path is not None:
        args.extend(["--config", str(config_path.expanduser().resolve())])
    return args


def render_systemd_unit(
    python_executable: str,
    *,
    config_path: Path | None = None,
    working_dir: Path | None = None,
) -> str:
    """Render a systemd --user service unit file for Linux."""
    args = _build_program_args(python_executable, config_path)
    exec_start = " ".join(shlex.quote(arg) for arg in args)
    wd = str((working_dir or Path.home()).expanduser())
    return (
        "[Unit]\n"
        "Description=Roon Cover Display for Chromecast\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={wd}\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def render_launchd_plist(
    python_executable: str,
    *,
    config_path: Path | None = None,
    log_path: Path | None = None,
) -> bytes:
    """Render a macOS launchd LaunchAgent XML plist."""
    resolved_log = str(
        (log_path or (Path.home() / "Library" / "Logs" / "roon-cover-display.log")).expanduser()
    )
    payload: dict[str, Any] = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": _build_program_args(python_executable, config_path),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": resolved_log,
        "StandardErrorPath": resolved_log,
        "EnvironmentVariables": {
            "PYTHONUNBUFFERED": "1",
        },
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def get_service_file_path(
    *, platform: str | None = None, home: Path | None = None
) -> Path:
    plat = _detect_platform(platform)
    base_home = (home or Path.home()).expanduser()
    if plat == "linux":
        return base_home / ".config" / "systemd" / "user" / SYSTEMD_UNIT_NAME
    return base_home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def _default_run_cmd(
    cmd: list[str], *, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=check, text=True, capture_output=True)


def install_service(
    *,
    config_path: Path | None = None,
    python_executable: str | None = None,
    platform: str | None = None,
    home: Path | None = None,
    dry_run: bool = False,
    run_cmd: RunCmdFn = _default_run_cmd,
) -> ServiceResult:
    """Install and start the user background service on Linux or macOS."""
    plat = _detect_platform(platform)
    base_home = (home or Path.home()).expanduser()
    py = python_executable or sys.executable
    service_file = get_service_file_path(platform=plat, home=base_home)

    if plat == "linux":
        content = render_systemd_unit(py, config_path=config_path, working_dir=base_home)
        commands: tuple[list[str], ...] = (
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT_NAME],
        )
        if not dry_run:
            service_file.parent.mkdir(parents=True, exist_ok=True)
            service_file.write_text(content, encoding="utf-8")
            for cmd in commands:
                run_cmd(cmd, check=True)
        return ServiceResult(
            platform=plat,
            service_file=service_file,
            content=content,
            commands=commands,
            message=(
                f"{'Would install' if dry_run else 'Installed and started'} systemd user service at {service_file}. "
                "Tip: run 'loginctl enable-linger $USER' if you want it to run while logged out."
            ),
        )

    # macOS launchd
    log_path = base_home / "Library" / "Logs" / "roon-cover-display.log"
    plist_bytes = render_launchd_plist(py, config_path=config_path, log_path=log_path)
    content = plist_bytes.decode("utf-8")
    uid = os.getuid()
    domain = f"gui/{uid}"
    commands = (
        ["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"],
        ["launchctl", "bootstrap", domain, str(service_file)],
    )
    if not dry_run:
        service_file.parent.mkdir(parents=True, exist_ok=True)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        service_file.write_bytes(plist_bytes)
        # Ignore bootout errors if service wasn't previously loaded
        run_cmd(commands[0], check=False)
        run_cmd(commands[1], check=True)
    return ServiceResult(
        platform=plat,
        service_file=service_file,
        content=content,
        commands=commands,
        message=(
            f"{'Would install' if dry_run else 'Installed and started'} macOS LaunchAgent at {service_file} "
            f"(logs: {log_path})."
        ),
    )


def uninstall_service(
    *,
    platform: str | None = None,
    home: Path | None = None,
    dry_run: bool = False,
    run_cmd: RunCmdFn = _default_run_cmd,
) -> ServiceResult:
    """Stop and remove the user background service on Linux or macOS."""
    plat = _detect_platform(platform)
    base_home = (home or Path.home()).expanduser()
    service_file = get_service_file_path(platform=plat, home=base_home)

    if plat == "linux":
        commands: tuple[list[str], ...] = (
            ["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT_NAME],
            ["systemctl", "--user", "daemon-reload"],
        )
        if not dry_run:
            run_cmd(commands[0], check=False)
            service_file.unlink(missing_ok=True)
            run_cmd(commands[1], check=False)
        return ServiceResult(
            platform=plat,
            service_file=service_file,
            content="",
            commands=commands,
            message=f"{'Would remove' if dry_run else 'Stopped and removed'} {service_file}.",
        )

    uid = os.getuid()
    commands = (["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"],)
    if not dry_run:
        run_cmd(commands[0], check=False)
        service_file.unlink(missing_ok=True)
    return ServiceResult(
        platform=plat,
        service_file=service_file,
        content="",
        commands=commands,
        message=f"{'Would remove' if dry_run else 'Stopped and removed'} {service_file}.",
    )


def service_status(
    *,
    platform: str | None = None,
    home: Path | None = None,
    run_cmd: RunCmdFn = _default_run_cmd,
) -> ServiceResult:
    """Inspect whether the user background service is installed and running."""
    plat = _detect_platform(platform)
    base_home = (home or Path.home()).expanduser()
    service_file = get_service_file_path(platform=plat, home=base_home)

    if plat == "linux":
        cmd = ["systemctl", "--user", "status", SYSTEMD_UNIT_NAME, "--no-pager"]
    else:
        cmd = ["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"]

    proc = run_cmd(cmd, check=False)
    output = (proc.stdout or proc.stderr or "").strip()
    installed = service_file.is_file()
    state_line = (
        f"Service file: {service_file} ({'installed' if installed else 'not installed'})"
    )
    return ServiceResult(
        platform=plat,
        service_file=service_file,
        content=output,
        commands=(cmd,),
        message=f"{state_line}\n{output}" if output else state_line,
    )
