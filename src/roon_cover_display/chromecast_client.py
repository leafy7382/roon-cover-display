"""Chromecast discovery and DefaultMediaReceiver casting wrapper (pychromecast v14+)."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

import pychromecast
from pychromecast.config import APP_DASHCAST, APP_MEDIA_RECEIVER
from pychromecast.controllers.dashcast import DashCastController

from roon_cover_display.config import ChromecastConfig
from roon_cover_display.models import DiscoveredChromecast

LOGGER = logging.getLogger(__name__)
DEFAULT_MEDIA_RECEIVER_APP_ID = APP_MEDIA_RECEIVER  # "CC1AD845"
DASHCAST_APP_ID = APP_DASHCAST  # "84912283"
ROON_CAST_APP_ID = "6242A3BE"
OWNED_RECEIVER_APP_IDS = frozenset({DEFAULT_MEDIA_RECEIVER_APP_ID, DASHCAST_APP_ID})
PHOTO_METADATA_TYPE = 4


class RoonCastActiveError(RuntimeError):
    """Raised when Roon's own Chromecast app is active on the target device."""


def _extract_discovered(cast: Any) -> DiscoveredChromecast:
    info = cast.cast_info
    return DiscoveredChromecast(
        friendly_name=str(info.friendly_name or info.host),
        model_name=str(info.model_name or "Chromecast"),
        host=str(info.host),
        port=int(info.port),
        uuid=str(info.uuid),
    )


def discover_chromecasts(
    *,
    timeout: float = 5.0,
    known_hosts: list[str] | None = None,
    get_chromecasts_fn: Callable[..., Any] = pychromecast.get_chromecasts,
    stop_discovery_fn: Callable[[Any], None] = pychromecast.stop_discovery,
) -> list[DiscoveredChromecast]:
    """Scan the LAN for Chromecast devices and return structured device metadata."""
    chromecasts, browser = get_chromecasts_fn(
        timeout=timeout,
        known_hosts=known_hosts or None,
    )
    try:
        devices = [_extract_discovered(cast) for cast in chromecasts]
    finally:
        for cast in chromecasts:
            try:
                cast.disconnect(timeout=1.0)
            except Exception:
                pass
        if browser is not None:
            try:
                stop_discovery_fn(browser)
            except Exception:
                pass

    return sorted(devices, key=lambda d: d.friendly_name.lower())


class ChromecastDisplay:
    """Manages a persistent connection to a target Chromecast for static frame casting."""

    def __init__(
        self,
        config: ChromecastConfig,
        *,
        get_listed_chromecasts_fn: Callable[..., Any] = pychromecast.get_listed_chromecasts,
        get_chromecast_from_host_fn: Callable[..., Any] = pychromecast.get_chromecast_from_host,
        stop_discovery_fn: Callable[[Any], None] = pychromecast.stop_discovery,
    ) -> None:
        self._config = config
        self._get_listed_chromecasts = get_listed_chromecasts_fn
        self._get_chromecast_from_host = get_chromecast_from_host_fn
        self._stop_discovery = stop_discovery_fn
        self._lock = threading.RLock()
        self._cast: Any | None = None
        self._browser: Any | None = None
        self._dashcast: Any | None = None
        self._active_web_url: str | None = None

    @property
    def is_configured(self) -> bool:
        with self._lock:
            return bool(
                (self._config.friendly_name and self._config.friendly_name.strip())
                or (self._config.host and self._config.host.strip())
            )

    @property
    def device_ip(self) -> str | None:
        with self._lock:
            if self._cast is not None and getattr(self._cast, "cast_info", None):
                return str(self._cast.cast_info.host)
            return self._config.host

    @property
    def device_name(self) -> str:
        with self._lock:
            if self._cast is not None and getattr(self._cast, "cast_info", None):
                info = self._cast.cast_info
                if info.friendly_name:
                    return str(info.friendly_name)
            return self._config.friendly_name or self._config.host or "Unconfigured"

    @property
    def active_app_id(self) -> str | None:
        with self._lock:
            if self._cast is None:
                return None
            return getattr(self._cast, "app_id", None)

    @property
    def is_owned_app_active(self) -> bool:
        with self._lock:
            return self.active_app_id in OWNED_RECEIVER_APP_IDS

    @property
    def is_roon_app_active(self) -> bool:
        with self._lock:
            return self.active_app_id == ROON_CAST_APP_ID

    def reconfigure(self, config: ChromecastConfig, *, connect: bool = True) -> None:
        """Switch target Chromecast live (quitting any owned session on the previous device)."""
        with self._lock:
            old_key = (self._config.friendly_name, self._config.host, self._config.port)
            new_key = (config.friendly_name, config.host, config.port)
            if connect and old_key == new_key and (self._cast is not None or not self.is_configured):
                self._config = config
                return
            if not connect and old_key == new_key and self._cast is None:
                self._config = config
                return

            try:
                self.quit_if_active()
            except Exception as err:
                LOGGER.debug("Error quitting previous Chromecast before switch: %s", err)
            self._disconnect_only()
            self._config = config

            if connect and self.is_configured:
                self.connect()

    def connect(self) -> None:
        """Discover (or directly address) and connect to the configured Chromecast."""
        with self._lock:
            self._disconnect_only()

            timeout = self._config.connect_timeout_seconds
            friendly_name = (self._config.friendly_name or "").strip() or None
            host = (self._config.host or "").strip() or None

            if friendly_name:
                known_hosts = [host] if host else None
                LOGGER.info(
                    "Discovering Chromecast '%s'%s",
                    friendly_name,
                    f" (known_host={host})" if host else "",
                )
                chromecasts, browser = self._get_listed_chromecasts(
                    friendly_names=[friendly_name],
                    known_hosts=known_hosts,
                    discovery_timeout=min(timeout, 10.0),
                    timeout=timeout,
                )
                self._browser = browser
                if not chromecasts:
                    self._disconnect_only()
                    raise RuntimeError(
                        f"Chromecast '{friendly_name}' was not found on the local network. "
                        "Verify the device is powered on and on the same LAN, or run "
                        "'roon-cover-display discover'."
                    )
                self._cast = chromecasts[0]
            elif host:
                LOGGER.info(
                    "Connecting directly to Chromecast at %s:%s", host, self._config.port
                )
                fallback_uuid = uuid.uuid5(
                    uuid.NAMESPACE_DNS, f"{host}:{self._config.port}"
                )
                self._cast = self._get_chromecast_from_host(
                    (host, self._config.port, fallback_uuid, None, host),
                    timeout=timeout,
                )
            else:
                raise ValueError(
                    "Either chromecast.friendly_name or chromecast.host must be set."
                )

            self._cast.wait(timeout=timeout)
            LOGGER.info(
                "Connected to Chromecast '%s' (%s)",
                self.device_name,
                self.device_ip or "unknown-ip",
            )

    def _play_image_once(self, url: str, title: str) -> None:
        if self._cast is None:
            raise RuntimeError("ChromecastDisplay is not connected.")

        # pychromecast's default MediaController has app_must_match=False, so if another
        # media-capable app (e.g., Spotify, YouTube, Netflix) is active, play_media()
        # would send LOAD to that app instead of DefaultMediaReceiver. Explicitly launch
        # DefaultMediaReceiver whenever it is not already the active app.
        if self._cast.app_id != DEFAULT_MEDIA_RECEIVER_APP_ID:
            LOGGER.info(
                "Launching DefaultMediaReceiver on '%s' (active app was %r)",
                self.device_name,
                self._cast.app_id,
            )
            self._cast.start_app(DEFAULT_MEDIA_RECEIVER_APP_ID)

        mc = self._cast.media_controller
        load_event = threading.Event()
        load_result: dict[str, Any] = {}

        def _on_load_reply(success: bool, response: dict[str, Any] | None) -> None:
            load_result["success"] = success
            load_result["response"] = response
            load_event.set()

        mc.play_media(
            url,
            "image/jpeg",
            title=title,
            thumb=url,
            stream_type="NONE",
            metadata={"metadataType": PHOTO_METADATA_TYPE, "title": title},
            callback_function=_on_load_reply,
        )
        mc.block_until_active(timeout=10.0)
        if load_event.wait(timeout=3.0) and load_result.get("success") is False:
            LOGGER.warning(
                "Chromecast '%s' failed to load %s (response=%s)",
                self.device_name,
                url,
                load_result.get("response"),
            )

    def _launch_dashcast_once(self, url: str) -> None:
        if self._cast is None:
            raise RuntimeError("ChromecastDisplay is not connected.")
        if self._dashcast is None:
            controller = DashCastController()
            self._cast.register_handler(controller)
            self._dashcast = controller

        # Because load_url(..., force=True) navigates the receiver WebView away from
        # DashCast's own Cast message listener, an already-running stale DashCast
        # session (e.g. after a daemon restart) cannot receive new load_url commands.
        # Force-relaunch DashCast cleanly when it is already active.
        if self._cast.app_id == DASHCAST_APP_ID:
            LOGGER.info(
                "Relaunching DashCast receiver cleanly on '%s' before loading %s",
                self.device_name,
                url,
            )
            self._cast.start_app(DASHCAST_APP_ID, force_launch=True)

        LOGGER.info(
            "Launching DashCast web display on '%s' -> %s (active app was %r)",
            self.device_name,
            url,
            self._cast.app_id,
        )
        # force=True navigates the receiver WebView directly to our local HTTP page
        # (avoiding HTTPS->HTTP iframe mixed-content blocking). Because the receiver
        # navigates away immediately, DashCast won't send a JS reply callback; wait
        # briefly for app_id to report APP_DASHCAST instead.
        self._dashcast.load_url(url, force=True)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self._cast.app_id == DASHCAST_APP_ID:
                break
            time.sleep(0.1)
        self._active_web_url = url

    def ensure_web_display(self, url: str) -> None:
        """Ensure the Chromecast is showing our live SSE web page via DashCast."""
        with self._lock:
            if not self.is_configured:
                LOGGER.debug("No Chromecast configured; web display available at %s", url)
                return
            if self._cast is None:
                self.connect()
            if self.active_app_id == ROON_CAST_APP_ID:
                raise RoonCastActiveError(
                    f"Roon Cast app ({ROON_CAST_APP_ID}) is active on '{self.device_name}'"
                )
            if (
                self.active_app_id == DASHCAST_APP_ID
                and self._active_web_url == url
            ):
                return
            try:
                self._launch_dashcast_once(url)
                return
            except RoonCastActiveError:
                raise
            except Exception as err:
                LOGGER.warning(
                    "Failed launching DashCast on '%s' (%s); reconnecting and retrying once...",
                    self.device_name,
                    err,
                )
            self.reconnect()
            if self.active_app_id == ROON_CAST_APP_ID:
                raise RoonCastActiveError(
                    f"Roon Cast app ({ROON_CAST_APP_ID}) is active on '{self.device_name}'"
                )
            self._launch_dashcast_once(url)

    def display_image(self, url: str, title: str = "Now Playing") -> None:
        """Cast a JPEG image URL via DefaultMediaReceiver, retrying once on disconnect."""
        with self._lock:
            if not self.is_configured:
                LOGGER.debug(
                    "No Chromecast configured; frame available at preview URL %s", url
                )
                return
            if self._cast is None:
                self.connect()
            if self.active_app_id == ROON_CAST_APP_ID:
                raise RoonCastActiveError(
                    f"Roon Cast app ({ROON_CAST_APP_ID}) is active on '{self.device_name}'"
                )
            self._active_web_url = None
            try:
                self._play_image_once(url, title)
                LOGGER.info("Cast updated on '%s': %s (%s)", self.device_name, title, url)
                return
            except RoonCastActiveError:
                raise
            except Exception as err:
                LOGGER.warning(
                    "Failed to cast to '%s' (%s); reconnecting and retrying once...",
                    self.device_name,
                    err,
                )
            self.reconnect()
            if self.active_app_id == ROON_CAST_APP_ID:
                raise RoonCastActiveError(
                    f"Roon Cast app ({ROON_CAST_APP_ID}) is active on '{self.device_name}'"
                )
            self._play_image_once(url, title)
            LOGGER.info("Cast recovered on '%s': %s (%s)", self.device_name, title, url)

    def update_image_if_active(self, url: str, title: str = "Now Playing") -> bool:
        """Update the displayed JPEG only if DefaultMediaReceiver is already active."""
        with self._lock:
            if not self.is_configured:
                return True
            if self._cast is None or self.active_app_id != DEFAULT_MEDIA_RECEIVER_APP_ID:
                LOGGER.debug(
                    "Skipping passive image update on '%s': active app_id is %r",
                    self.device_name,
                    self.active_app_id,
                )
                return False
            self._play_image_once(url, title)
            LOGGER.info("Cast updated on '%s': %s (%s)", self.device_name, title, url)
            return True

    def quit_if_active(self) -> bool:
        """Quit our active receiver (DefaultMediaReceiver or DashCast) without disturbing other apps."""
        with self._lock:
            if self._cast is None:
                return False
            app_id = self.active_app_id
            if app_id not in OWNED_RECEIVER_APP_IDS:
                LOGGER.debug(
                    "Not quitting Chromecast '%s': active app_id is %r (owned=%r)",
                    self.device_name,
                    app_id,
                    sorted(OWNED_RECEIVER_APP_IDS),
                )
                return False
            LOGGER.info(
                "Returning Chromecast '%s' to ambient screen (quitting app %s)",
                self.device_name,
                app_id,
            )
            self._active_web_url = None
            self._cast.quit_app()
            return True

    def reconnect(self) -> None:
        """Reconnect cleanly to the configured Chromecast."""
        with self._lock:
            self._disconnect_only()
            self.connect()

    def _disconnect_only(self) -> None:
        with self._lock:
            self._dashcast = None
            self._active_web_url = None
            if self._cast is not None:
                try:
                    self._cast.disconnect(timeout=2.0)
                except Exception as err:
                    LOGGER.debug("Error disconnecting Chromecast: %s", err)
                self._cast = None
            if self._browser is not None:
                try:
                    self._stop_discovery(self._browser)
                except Exception as err:
                    LOGGER.debug("Error stopping CastBrowser discovery: %s", err)
                self._browser = None

    def close(self, *, quit_active: bool = False) -> None:
        """Cleanly shut down the Chromecast connection and discovery browser."""
        with self._lock:
            if quit_active:
                try:
                    self.quit_if_active()
                except Exception as err:
                    LOGGER.debug("Error quitting Chromecast app on shutdown: %s", err)
            self._disconnect_only()
