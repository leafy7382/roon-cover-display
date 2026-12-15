"""Command-line interface for roon-cover-display."""

from __future__ import annotations

import logging
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from roon_cover_display import __version__
from roon_cover_display.chromecast_client import ChromecastDisplay, discover_chromecasts
from roon_cover_display.config import ChromecastConfig, load_config
from roon_cover_display.controller import DisplayController
from roon_cover_display.http_server import FrameServer
from roon_cover_display.models import (
    DiscoveredChromecast,
    PlaybackState,
    TrackInfo,
    ZoneSnapshot,
)
from roon_cover_display.renderer import render_now_playing
from roon_cover_display.roon_client import RoonMonitor, discover_roon_cores
from roon_cover_display.roon_settings import (
    RoonExtensionServices,
    UiSettings,
    UiSettingsStore,
)
from roon_cover_display.service import (
    install_service,
    service_status,
    uninstall_service,
)

app = typer.Typer(
    name="roon-cover-display",
    help="Display the now-playing Roon album art and metadata on a LAN Chromecast device.",
    no_args_is_help=True,
)
service_app = typer.Typer(
    help="Install, uninstall, or inspect the background user service (Linux systemd / macOS launchd).",
    no_args_is_help=True,
)
app.add_typer(service_app, name="service")
console = Console()


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        # Keep third-party chatty loggers tidy unless --verbose is requested.
        for noisy in ("httpx", "httpcore", "pychromecast", "zeroconf", "urllib3"):
            logging.getLogger(noisy).setLevel(logging.WARNING)


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"roon-cover-display {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = False,
) -> None:
    """Roon Cover Display CLI."""


@app.command()
def run(
    config_file: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to TOML configuration file (e.g., config.toml).",
        ),
    ] = None,
    zone: Annotated[
        str | None,
        typer.Option(
            "--zone",
            "-z",
            help="Optional Roon zone name to follow (omit to auto-follow whichever zone is playing).",
        ),
    ] = None,
    chromecast: Annotated[
        str | None,
        typer.Option(
            "--chromecast",
            "--cast",
            help="Target Chromecast friendly name or IP address.",
        ),
    ] = None,
    chromecast_host: Annotated[
        str | None,
        typer.Option(
            "--chromecast-host",
            help="Target Chromecast IP address (direct connection or known_host).",
        ),
    ] = None,
    roon_host: Annotated[
        str | None,
        typer.Option("--roon-host", help="Optional Roon Core IP/hostname."),
    ] = None,
    roon_port: Annotated[
        int | None,
        typer.Option("--roon-port", help="Optional Roon Core HTTP/WS API port."),
    ] = None,
    port: Annotated[
        int | None,
        typer.Option("--port", help="Local HTTP frame server listen port."),
    ] = None,
    advertise_host: Annotated[
        str | None,
        typer.Option(
            "--advertise-host",
            help="Override LAN IP advertised to the Chromecast for image fetches.",
        ),
    ] = None,
    idle_timeout: Annotated[
        float | None,
        typer.Option(
            "--idle-timeout",
            help="Seconds after pause/stop before quitting Cast back to ambient mode.",
        ),
    ] = None,
    cast_mode: Annotated[
        str | None,
        typer.Option(
            "--cast-mode",
            help="Cast rendering mode: 'web' (smooth DashCast + SSE partial updates) or 'image' (JPEG).",
        ),
    ] = None,
    show_queue: Annotated[
        bool | None,
        typer.Option(
            "--show-queue/--no-show-queue",
            help="Show the Minimal Inline 'Up Next' queue below the track info.",
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Enable debug logging."),
    ] = False,
) -> None:
    """Run the live Roon-to-Chromecast cover art display daemon."""
    _configure_logging(verbose)

    cli_overrides: dict[str, Any] = {
        "roon": {
            "zone_name": zone,
            "core_host": roon_host,
            "core_port": roon_port,
        },
        "chromecast": {
            "friendly_name": chromecast,
            "host": chromecast_host,
        },
        "display": {
            "cast_mode": cast_mode,
            "show_queue": show_queue,
        },
        "server": {
            "port": port,
            "advertise_host": advertise_host,
        },
        "lifecycle": {
            "idle_timeout_seconds": idle_timeout,
        },
    }

    try:
        cfg = load_config(config_file, cli_overrides=cli_overrides)
        cfg.validate_for_run(require_chromecast=False)
    except (FileNotFoundError, ValueError) as err:
        console.print(f"[red]Configuration error:[/red] {err}")
        raise typer.Exit(code=2) from err

    stop_event = threading.Event()
    logger = logging.getLogger(__name__)

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %s; shutting down cleanly...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    # Scan LAN Chromecasts once at startup so the Roon Settings dropdown is populated.
    casts_lock = threading.Lock()
    discovered_casts: list[DiscoveredChromecast] = []
    last_cast_scan = 0.0
    known_hosts = [cfg.chromecast.host] if cfg.chromecast.host else None
    try:
        discovered_casts = discover_chromecasts(timeout=3.0, known_hosts=known_hosts)
        last_cast_scan = time.monotonic()
    except Exception as err:
        logger.debug("Initial Chromecast discovery skipped: %s", err)

    settings_store = UiSettingsStore(cfg.roon.settings_file)
    saved_ui = settings_store.load()
    explicit_chromecast_passed = bool(
        chromecast or chromecast_host or cfg.chromecast.friendly_name or cfg.chromecast.host
    )

    if saved_ui is not None:
        initial_ui = saved_ui
        # Allow explicit CLI flags on this launch to override persisted Roon UI values.
        overrides: dict[str, Any] = {}
        if chromecast or chromecast_host:
            cli_ui = UiSettings.from_app_config(cfg, discovered_casts)
            overrides["chromecast_target"] = cli_ui.chromecast_target
            overrides["chromecast_custom"] = cli_ui.chromecast_custom
        if zone is not None:
            overrides["zone_name"] = zone.strip() or "*"
        if cast_mode is not None:
            overrides["cast_mode"] = cast_mode.strip().lower()
        if show_queue is not None:
            overrides["show_queue"] = show_queue
        if idle_timeout is not None:
            overrides["idle_timeout_seconds"] = int(round(idle_timeout))
        if overrides:
            initial_ui = UiSettings(**{**initial_ui.to_values_dict(), **overrides})
    else:
        initial_ui = UiSettings.from_app_config(cfg, discovered_casts)
        if not explicit_chromecast_passed:
            logger.info(
                "No Chromecast configured yet; select one in Roon -> Settings -> Extensions -> '%s' -> Settings.",
                cfg.roon.display_name,
            )

    # Sync runtime configs with resolved initial UI settings.
    cast_name, cast_host = initial_ui.resolve_chromecast(discovered_casts)
    width, height = initial_ui.parsed_resolution()
    cfg = cfg.model_copy(
        update={
            "roon": cfg.roon.model_copy(update={"zone_name": initial_ui.zone_name}),
            "chromecast": cfg.chromecast.model_copy(
                update={"friendly_name": cast_name, "host": cast_host}
            ),
            "display": cfg.display.model_copy(
                update={
                    "cast_mode": initial_ui.cast_mode,
                    "width": width,
                    "height": height,
                    "show_paused_badge": initial_ui.show_paused_badge,
                    "show_zone_name": initial_ui.show_zone_name,
                    "show_progress_bar": initial_ui.show_progress_bar,
                    "show_queue": initial_ui.show_queue,
                }
            ),
            "lifecycle": cfg.lifecycle.model_copy(
                update={"idle_timeout_seconds": float(initial_ui.idle_timeout_seconds)}
            ),
        }
    )

    cast_display = ChromecastDisplay(cfg.chromecast)
    frame_server = FrameServer(
        bind_host=cfg.server.bind_host,
        port=cfg.server.port,
        advertise_host=cfg.server.advertise_host,
    )

    apply_executor = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="settings-apply"
    )
    scan_executor = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="cast-rescan"
    )

    def _get_cached_chromecasts() -> list[DiscoveredChromecast]:
        with casts_lock:
            return list(discovered_casts)

    roon_monitor_ref: list[RoonMonitor] = []
    controller_ref: list[DisplayController] = []

    def _get_live_zones() -> list[ZoneSnapshot]:
        if not roon_monitor_ref:
            return []
        try:
            return roon_monitor_ref[0].list_zones()
        except Exception:
            return []

    def _apply_ui_settings(new_settings: UiSettings) -> None:
        try:
            settings_store.save(new_settings)
        except Exception as err:
            logger.warning("Failed persisting UI settings: %s", err)

        cached = _get_cached_chromecasts()
        new_cast_name, new_cast_host = new_settings.resolve_chromecast(cached)
        new_cast_cfg = ChromecastConfig(
            friendly_name=new_cast_name,
            host=new_cast_host,
            port=cfg.chromecast.port,
            connect_timeout_seconds=cfg.chromecast.connect_timeout_seconds,
        )

        cast_error: str | None = None
        try:
            cast_display.reconfigure(new_cast_cfg, connect=new_settings.enabled)
            frame_server.update_advertise_host(cast_display.device_ip)
        except Exception as err:
            cast_error = str(err)
            logger.warning("Failed reconfiguring Chromecast: %s", err)

        if roon_monitor_ref:
            roon_monitor_ref[0].set_zone_name(new_settings.zone_name)

        new_w, new_h = new_settings.parsed_resolution()
        new_display_cfg = cfg.display.model_copy(
            update={
                "cast_mode": new_settings.cast_mode,
                "width": new_w,
                "height": new_h,
                "show_paused_badge": new_settings.show_paused_badge,
                "show_zone_name": new_settings.show_zone_name,
                "show_progress_bar": new_settings.show_progress_bar,
                "show_queue": new_settings.show_queue,
            }
        )
        new_lifecycle_cfg = cfg.lifecycle.model_copy(
            update={"idle_timeout_seconds": float(new_settings.idle_timeout_seconds)}
        )

        if controller_ref:
            controller_ref[0].update_settings(
                display_config=new_display_cfg,
                lifecycle_config=new_lifecycle_cfg,
                enabled=new_settings.enabled,
                force_refresh=True,
            )

        if not new_settings.enabled:
            extension_services.set_status("Casting paused in Settings", is_error=False)
        elif cast_error:
            extension_services.set_status(f"Chromecast error: {cast_error}", is_error=True)
        elif not cast_display.is_configured:
            extension_services.set_status(
                "Preview only — open Settings to select a Chromecast", is_error=False
            )
        else:
            extension_services.set_status(
                f"Settings saved — target: {cast_display.device_name}", is_error=False
            )

    def _on_settings_saved(new_settings: UiSettings) -> None:
        logger.info(
            "Settings updated from Roon UI (enabled=%s, target=%s, zone=%s, res=%s, idle=%ss)",
            new_settings.enabled,
            new_settings.chromecast_target,
            new_settings.zone_name,
            new_settings.resolution,
            new_settings.idle_timeout_seconds,
        )
        apply_executor.submit(_apply_ui_settings, new_settings)

    def _on_settings_opened() -> None:
        nonlocal last_cast_scan
        now = time.monotonic()
        with casts_lock:
            if now - last_cast_scan < 15.0:
                return
            last_cast_scan = now

        def _bg_rescan() -> None:
            try:
                fresh = discover_chromecasts(timeout=3.0)
            except Exception as err:
                logger.debug("Background Chromecast rescan failed: %s", err)
                return
            with casts_lock:
                nonlocal discovered_casts
                old_sig = [(d.friendly_name, d.host) for d in discovered_casts]
                new_sig = [(d.friendly_name, d.host) for d in fresh]
                if fresh and new_sig != old_sig:
                    discovered_casts = fresh
                    changed = True
                else:
                    changed = False
            if changed:
                extension_services.push_settings_update()

        scan_executor.submit(_bg_rescan)

    extension_services = RoonExtensionServices(
        initial_settings=initial_ui,
        get_zones=_get_live_zones,
        get_chromecasts=_get_cached_chromecasts,
        on_settings_saved=_on_settings_saved,
        on_settings_opened=_on_settings_opened,
    )

    roon_monitor = RoonMonitor(cfg.roon, extension_services=extension_services)
    roon_monitor_ref.append(roon_monitor)

    controller = DisplayController(
        image_fetcher=roon_monitor,
        frame_publisher=frame_server,
        cast_target=cast_display,
        display_config=cfg.display,
        lifecycle_config=cfg.lifecycle,
        enabled=initial_ui.enabled,
        on_status=lambda msg, err: extension_services.set_status(msg, is_error=err),
        get_zones=_get_live_zones,
    )
    controller_ref.append(controller)

    try:
        initial_cast_error: str | None = None
        if initial_ui.enabled and cast_display.is_configured:
            try:
                cast_display.connect()
            except Exception as err:
                initial_cast_error = str(err)
                logger.warning(
                    "Initial Chromecast connection failed (%s); continuing so you can configure it in Roon Settings.",
                    err,
                )

        frame_server.start(chromecast_ip=cast_display.device_ip)
        console.print(
            f"[green]Ready:[/green] Web display at {frame_server.web_display_url} "
            f"(JPEG preview at {frame_server.preview_url})"
        )

        if not initial_ui.enabled:
            extension_services.set_status("Casting paused in Settings", is_error=False)
        elif initial_cast_error:
            extension_services.set_status(
                f"Chromecast error: {initial_cast_error}", is_error=True
            )
        elif not cast_display.is_configured:
            extension_services.set_status(
                "Open Settings to choose a Chromecast device", is_error=False
            )
        else:
            extension_services.set_status(
                f"Ready — waiting for playback ({cast_display.device_name})",
                is_error=False,
            )

        def _prompt_approval() -> None:
            console.print(
                f"[yellow]Action needed in Roon:[/yellow] Open [bold]Settings -> Extensions[/bold] "
                f"and click [bold]Enable[/bold] next to [bold]{cfg.roon.display_name}[/bold]."
            )

        roon_monitor.connect(
            stop_event=stop_event,
            on_waiting_approval=_prompt_approval,
        )
        controller.start()
        roon_monitor.subscribe(
            controller.on_zone_snapshot,
            on_seek=controller.on_seek,
            on_queue=controller.on_queue,
        )

        zone_desc = (
            "[bold]auto (active zone)[/bold]"
            if cfg.roon.is_auto_zone
            else f"[bold]{cfg.roon.zone_name}[/bold]"
        )
        cast_desc = (
            f"[bold]{cast_display.device_name}[/bold]"
            if cast_display.is_configured
            else "[yellow]unconfigured (set in Roon -> Settings -> Extensions)[/yellow]"
        )
        console.print(
            f"[green]Monitoring Roon zone[/green] {zone_desc} "
            f"-> Chromecast {cast_desc} "
            f"(idle timeout: {cfg.lifecycle.idle_timeout_seconds:g}s). "
            f"Configure live in Roon Remote -> Settings -> Extensions. Press Ctrl+C to stop."
        )
        while not stop_event.wait(timeout=0.5):
            pass
    except InterruptedError:
        console.print("[yellow]Startup interrupted.[/yellow]")
    except Exception as err:
        console.print(f"[red]Error:[/red] {err}")
        raise typer.Exit(code=1) from err
    finally:
        apply_executor.shutdown(wait=False, cancel_futures=True)
        scan_executor.shutdown(wait=False, cancel_futures=True)
        roon_monitor.close()
        controller.stop(quit_active=True)
        frame_server.stop()
        cast_display.close(quit_active=False)


@app.command()
def discover(
    timeout: Annotated[
        float,
        typer.Option("--timeout", "-t", help="Chromecast discovery timeout in seconds."),
    ] = 5.0,
    known_host: Annotated[
        list[str] | None,
        typer.Option(
            "--known-host",
            help="Optional Chromecast IP to query directly (repeatable).",
        ),
    ] = None,
    zones: Annotated[
        bool,
        typer.Option(
            "--zones",
            help="Also connect/pair with Roon Core and list available Roon zones.",
        ),
    ] = False,
    config_file: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Optional TOML config file for Roon state/host."),
    ] = None,
    roon_host: Annotated[
        str | None,
        typer.Option("--roon-host", help="Optional Roon Core IP/hostname."),
    ] = None,
    roon_port: Annotated[
        int | None,
        typer.Option("--roon-port", help="Optional Roon Core API port."),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Enable debug logging."),
    ] = False,
) -> None:
    """Discover Chromecast devices, Roon Cores, and (optionally) Roon zones on the LAN."""
    _configure_logging(verbose)

    console.print(f"Scanning for Chromecast devices ({timeout:g}s)...")
    casts = discover_chromecasts(timeout=timeout, known_hosts=known_host)
    if casts:
        table = Table(title="Discovered Chromecast Devices")
        table.add_column("Friendly Name", style="bold cyan")
        table.add_column("Model")
        table.add_column("Host")
        table.add_column("Port")
        table.add_column("UUID", style="dim")
        for dev in casts:
            table.add_row(
                dev.friendly_name, dev.model_name, dev.host, str(dev.port), dev.uuid
            )
        console.print(table)
    else:
        console.print("[yellow]No Chromecast devices discovered on the LAN.[/yellow]")

    console.print("Scanning for Roon Cores...")
    cores = discover_roon_cores()
    if cores:
        core_table = Table(title="Discovered Roon Cores")
        core_table.add_column("Host", style="bold green")
        core_table.add_column("Port")
        core_table.add_column("Core ID", style="dim")
        for core in cores:
            core_table.add_row(core.host, str(core.port), core.core_id or "")
        console.print(core_table)
    else:
        console.print("[yellow]No Roon Cores discovered via UDP multicast.[/yellow]")

    if zones:
        effective_host = roon_host or (cores[0].host if cores else None)
        effective_port = roon_port or (cores[0].port if cores and not roon_host else None)
        cfg = load_config(
            config_file,
            cli_overrides={
                "roon": {
                    "core_host": effective_host,
                    "core_port": effective_port,
                }
            },
        )
        monitor = RoonMonitor(cfg.roon)
        try:
            monitor.connect(
                on_waiting_approval=lambda: console.print(
                    f"[yellow]Approve '{cfg.roon.display_name}' in Roon -> Settings -> Extensions.[/yellow]"
                )
            )
            zone_list = monitor.list_zones()
            if zone_list:
                ztable = Table(title="Roon Zones")
                ztable.add_column("Zone Name", style="bold magenta")
                ztable.add_column("State")
                ztable.add_column("Now Playing")
                for z in zone_list:
                    np = ""
                    if z.track:
                        parts = [p for p in (z.track.title, z.track.artist) if p]
                        np = " — ".join(parts)
                    ztable.add_row(z.zone_name, str(z.state), np)
                console.print(ztable)
            else:
                console.print("[yellow]No zones reported by Roon Core.[/yellow]")
        except Exception as err:
            console.print(f"[red]Could not list Roon zones:[/red] {err}")
            raise typer.Exit(code=1) from err
        finally:
            monitor.close()


@app.command()
def preview(
    output: Annotated[
        Path,
        typer.Option("--output", "-o", help="Destination JPEG file path."),
    ] = Path("preview.jpg"),
    image: Annotated[
        Path | None,
        typer.Option("--image", "-i", help="Optional local album cover image file."),
    ] = None,
    title: Annotated[
        str,
        typer.Option("--title", help="Sample track title."),
    ] = "So What",
    artist: Annotated[
        str,
        typer.Option("--artist", help="Sample artist name."),
    ] = "Miles Davis",
    album: Annotated[
        str,
        typer.Option("--album", help="Sample album title."),
    ] = "Kind of Blue",
    zone: Annotated[
        str,
        typer.Option("--zone", "-z", help="Sample Roon zone label."),
    ] = "Living Room",
    paused: Annotated[
        bool,
        typer.Option("--paused", help="Render with PAUSED badge."),
    ] = False,
    width: Annotated[
        int | None,
        typer.Option("--width", help="Output width in pixels."),
    ] = None,
    height: Annotated[
        int | None,
        typer.Option("--height", help="Output height in pixels."),
    ] = None,
    config_file: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Optional TOML config for display styling."),
    ] = None,
) -> None:
    """Render a sample Now Playing JPEG locally for visual verification."""
    cfg = load_config(
        config_file,
        cli_overrides={"display": {"width": width, "height": height}},
    )
    cover_bytes: bytes | None = None
    if image is not None:
        resolved = image.expanduser()
        if not resolved.is_file():
            console.print(f"[red]Image file not found:[/red] {resolved}")
            raise typer.Exit(code=2)
        cover_bytes = resolved.read_bytes()

    snapshot = ZoneSnapshot(
        zone_id="preview",
        zone_name=zone,
        state=PlaybackState.PAUSED if paused else PlaybackState.PLAYING,
        track=TrackInfo(title=title, artist=artist, album=album),
    )
    jpeg = render_now_playing(snapshot, cover_bytes, cfg.display)
    out_path = output.expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(jpeg)
    console.print(
        f"[green]Rendered preview:[/green] {out_path} "
        f"({cfg.display.width}x{cfg.display.height}, {len(jpeg) / 1024:.1f} KiB)"
    )


@service_app.command("install")
def service_install_cmd(
    config_file: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Optional TOML config file path to pass to the background service.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Print the generated systemd unit or launchd plist without installing it.",
        ),
    ] = False,
) -> None:
    """Install and start roon-cover-display as a background user service."""
    try:
        res = install_service(config_path=config_file, dry_run=dry_run)
    except Exception as err:
        console.print(f"[red]Failed to install service:[/red] {err}")
        raise typer.Exit(code=1) from err

    console.print(f"[green]{res.message}[/green]")
    if dry_run:
        console.print(res.content)


@service_app.command("uninstall")
def service_uninstall_cmd(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show what would be removed without making changes."),
    ] = False,
) -> None:
    """Stop and remove the background user service."""
    try:
        res = uninstall_service(dry_run=dry_run)
    except Exception as err:
        console.print(f"[red]Failed to uninstall service:[/red] {err}")
        raise typer.Exit(code=1) from err
    console.print(f"[green]{res.message}[/green]")


@service_app.command("status")
def service_status_cmd() -> None:
    """Show the status of the installed background user service."""
    try:
        res = service_status()
    except Exception as err:
        console.print(f"[red]Failed to inspect service status:[/red] {err}")
        raise typer.Exit(code=1) from err
    console.print(res.message)
