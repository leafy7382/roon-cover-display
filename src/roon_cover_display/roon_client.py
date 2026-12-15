"""Roon Core discovery, authentication token persistence, zone monitoring, and art fetching."""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from roonapi import RoonApi
from roonapi.constants import (
    SERVICE_BROWSE,
    SERVICE_PING,
    SERVICE_REGISTRY,
    SERVICE_SETTINGS,
    SERVICE_STATUS,
    SERVICE_TRANSPORT,
    SOOD_MULTICAST_IP,
    SOOD_PORT,
)
from roonapi.roonapisocket import RoonApiWebSocket
from roonapi.soodmessage import FormatException, SOODMessage

from roon_cover_display.config import RoonConfig
from roon_cover_display.models import (
    DiscoveredRoonCore,
    PlaybackState,
    QueueItem,
    TrackInfo,
    ZoneSnapshot,
)
from roon_cover_display.roon_settings import RoonExtensionServices

LOGGER = logging.getLogger(__name__)
DEFAULT_ROON_PORT = 9330


@dataclass(frozen=True, slots=True)
class SavedRoonState:
    """Persisted Roon Core pairing credentials."""

    core_id: str | None = None
    host: str | None = None
    port: int | None = None
    token: str | None = None


class RoonStateStore:
    """Atomic JSON persistence for Roon pairing tokens."""

    def __init__(self, path: Path) -> None:
        self._path = path.expanduser()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> SavedRoonState:
        if not self._path.is_file():
            return SavedRoonState()
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return SavedRoonState()
            raw_port = data.get("port")
            port = int(raw_port) if raw_port is not None else None
            return SavedRoonState(
                core_id=str(data["core_id"]) if data.get("core_id") else None,
                host=str(data["host"]) if data.get("host") else None,
                port=port,
                token=str(data["token"]) if data.get("token") else None,
            )
        except (OSError, ValueError, TypeError) as err:
            LOGGER.warning("Ignoring unreadable Roon state file %s: %s", self._path, err)
            return SavedRoonState()

    def save(self, state: SavedRoonState) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "core_id": state.core_id,
            "host": state.host,
            "port": state.port,
            "token": state.token,
        }
        tmp_path = self._path.with_suffix(f"{self._path.suffix}.tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.write("\n")
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        os.replace(tmp_path, self._path)


def parse_zone_snapshot(zone_id: str, zone_data: Mapping[str, Any]) -> ZoneSnapshot:
    """Parse a raw Roon zone dictionary into a normalized ZoneSnapshot."""
    display_name = str(zone_data.get("display_name") or zone_id).strip()
    state = PlaybackState.from_roon(zone_data.get("state"))
    now_playing = zone_data.get("now_playing")
    track: TrackInfo | None = None
    seek_position: int | None = None

    raw_top_seek = zone_data.get("seek_position")
    if isinstance(raw_top_seek, (int, float)) and not isinstance(raw_top_seek, bool):
        seek_position = int(raw_top_seek)

    if isinstance(now_playing, Mapping):
        three_line = now_playing.get("three_line")
        two_line = now_playing.get("two_line")
        one_line = now_playing.get("one_line")

        title = ""
        artist = ""
        album = ""

        if isinstance(three_line, Mapping):
            title = str(three_line.get("line1") or "").strip()
            artist = str(three_line.get("line2") or "").strip()
            album = str(three_line.get("line3") or "").strip()
        elif isinstance(two_line, Mapping):
            title = str(two_line.get("line1") or "").strip()
            artist = str(two_line.get("line2") or "").strip()
        elif isinstance(one_line, Mapping):
            title = str(one_line.get("line1") or "").strip()

        raw_image_key = now_playing.get("image_key")
        image_key = str(raw_image_key).strip() if raw_image_key else None
        if image_key == "":
            image_key = None

        raw_length = now_playing.get("length")
        length_seconds = (
            int(raw_length)
            if isinstance(raw_length, (int, float)) and not isinstance(raw_length, bool)
            else None
        )

        if seek_position is None:
            raw_np_seek = now_playing.get("seek_position")
            if isinstance(raw_np_seek, (int, float)) and not isinstance(raw_np_seek, bool):
                seek_position = int(raw_np_seek)

        if title or artist or album or image_key:
            track = TrackInfo(
                title=title or "Unknown Track",
                artist=artist,
                album=album,
                image_key=image_key,
                length_seconds=length_seconds,
            )

    raw_remaining = zone_data.get("queue_items_remaining")
    queue_items_remaining = (
        max(0, int(raw_remaining))
        if isinstance(raw_remaining, (int, float)) and not isinstance(raw_remaining, bool)
        else 0
    )

    output_names: list[str] = []
    raw_outputs = zone_data.get("outputs")
    if isinstance(raw_outputs, list):
        for output in raw_outputs:
            if isinstance(output, Mapping):
                out_name = str(output.get("display_name") or "").strip()
                if out_name and out_name not in output_names:
                    output_names.append(out_name)

    return ZoneSnapshot(
        zone_id=str(zone_id),
        zone_name=display_name,
        state=state,
        track=track,
        seek_position=seek_position,
        queue_items_remaining=queue_items_remaining,
        output_names=tuple(output_names),
    )


def parse_queue_item(raw: Mapping[str, Any]) -> QueueItem | None:
    """Parse a single Roon transport queue item dict into a QueueItem."""
    if not isinstance(raw, Mapping):
        return None
    raw_id = raw.get("queue_item_id")
    if not isinstance(raw_id, (int, float)) or isinstance(raw_id, bool):
        return None

    three_line = raw.get("three_line")
    two_line = raw.get("two_line")
    one_line = raw.get("one_line")

    title = ""
    artist = ""
    album = ""
    if isinstance(three_line, Mapping):
        title = str(three_line.get("line1") or "").strip()
        artist = str(three_line.get("line2") or "").strip()
        album = str(three_line.get("line3") or "").strip()
    elif isinstance(two_line, Mapping):
        title = str(two_line.get("line1") or "").strip()
        artist = str(two_line.get("line2") or "").strip()
    elif isinstance(one_line, Mapping):
        title = str(one_line.get("line1") or "").strip()

    raw_image_key = raw.get("image_key")
    image_key = str(raw_image_key).strip() if raw_image_key else None
    if image_key == "":
        image_key = None

    raw_length = raw.get("length")
    length_seconds = (
        int(raw_length)
        if isinstance(raw_length, (int, float)) and not isinstance(raw_length, bool)
        else None
    )

    return QueueItem(
        queue_item_id=int(raw_id),
        title=title or "Unknown Track",
        artist=artist,
        album=album,
        image_key=image_key,
        length_seconds=length_seconds,
    )


def apply_queue_message(
    current: Sequence[QueueItem], msg: Mapping[str, Any]
) -> list[QueueItem]:
    """Apply a Roon subscribe_queue payload ('items' full snapshot or 'changes' delta)."""
    if not isinstance(msg, Mapping):
        return list(current)

    if isinstance(msg.get("items"), list):
        parsed: list[QueueItem] = []
        for raw in msg["items"]:
            item = parse_queue_item(raw)
            if item is not None:
                parsed.append(item)
        return parsed

    changes = msg.get("changes")
    if not isinstance(changes, list):
        return list(current)

    updated = list(current)
    for change in changes:
        if not isinstance(change, Mapping):
            continue
        op = str(change.get("operation") or "").strip().lower()
        raw_idx = change.get("index")
        if not isinstance(raw_idx, (int, float)) or isinstance(raw_idx, bool):
            continue
        idx = max(0, int(raw_idx))

        if op == "remove":
            raw_count = change.get("count")
            count = (
                max(0, int(raw_count))
                if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool)
                else 0
            )
            if idx < len(updated) and count > 0:
                del updated[idx : idx + count]
        elif op == "insert":
            raw_items = change.get("items")
            if isinstance(raw_items, list):
                new_items = [
                    parsed_item
                    for raw in raw_items
                    if (parsed_item := parse_queue_item(raw)) is not None
                ]
                insert_at = min(idx, len(updated))
                updated[insert_at:insert_at] = new_items

    return updated


def find_zone_by_name(
    zones: Mapping[str, Mapping[str, Any]], target_name: str
) -> ZoneSnapshot | None:
    """Find a Roon zone matching target_name (exact, case-insensitive, or grouped output)."""
    wanted = target_name.strip()
    if not wanted:
        return None
    wanted_lower = wanted.lower()

    # 1. Exact display_name match
    for zone_id, zone_data in zones.items():
        if str(zone_data.get("display_name") or "").strip() == wanted:
            return parse_zone_snapshot(zone_id, zone_data)

    # 2. Case-insensitive display_name match
    for zone_id, zone_data in zones.items():
        if str(zone_data.get("display_name") or "").strip().lower() == wanted_lower:
            return parse_zone_snapshot(zone_id, zone_data)

    # 3. Grouped zone containing a matching output display_name
    for zone_id, zone_data in zones.items():
        outputs = zone_data.get("outputs")
        if isinstance(outputs, list):
            for output in outputs:
                if (
                    isinstance(output, Mapping)
                    and str(output.get("display_name") or "").strip().lower()
                    == wanted_lower
                ):
                    return parse_zone_snapshot(zone_id, zone_data)

    return None


def select_active_zone(
    zones: Mapping[str, Mapping[str, Any]],
    *,
    preferred_zone_id: str | None = None,
    changed_ids: Sequence[str] | None = None,
) -> ZoneSnapshot | None:
    """Automatically choose the most relevant active zone across all Roon zones.

    Selection priority:
    1. Keep following ``preferred_zone_id`` if it is still PLAYING (avoids flicker
       when multiple rooms play simultaneously).
    2. Otherwise pick any PLAYING zone (preferring one in ``changed_ids`` if given,
       else alphabetical by zone name).
    3. If nothing is PLAYING, keep reporting ``preferred_zone_id`` if it still exists
       so LOADING / PAUSED / STOPPED transitions drive the idle timer cleanly.
    4. Otherwise return the first PAUSED zone if any, or ``None``.
    """
    snapshots = [parse_zone_snapshot(zid, zdata) for zid, zdata in zones.items()]
    if not snapshots:
        return None

    by_id = {snap.zone_id: snap for snap in snapshots}
    playing = [snap for snap in snapshots if snap.state == PlaybackState.PLAYING]

    if playing:
        if preferred_zone_id and preferred_zone_id in by_id:
            preferred = by_id[preferred_zone_id]
            if preferred.state == PlaybackState.PLAYING:
                return preferred

        if changed_ids:
            changed_set = set(changed_ids)
            changed_playing = [s for s in playing if s.zone_id in changed_set]
            if changed_playing:
                return min(changed_playing, key=lambda s: s.zone_name.lower())

        return min(playing, key=lambda s: s.zone_name.lower())

    if preferred_zone_id and preferred_zone_id in by_id:
        return by_id[preferred_zone_id]

    paused = [snap for snap in snapshots if snap.state == PlaybackState.PAUSED]
    if paused:
        return min(paused, key=lambda s: s.zone_name.lower())

    return None


def _build_sood_query(tid: str | None = None) -> bytes:
    """Build a Roon SOOD discovery query with a fresh transaction ID (_tid)."""
    transaction_id = (tid or str(uuid.uuid4())).encode("ascii")
    service_id = b"00720724-5143-4a9b-abac-0e50cba674bb"
    return (
        b"SOOD\x02Q"
        b"\x10query_service_id\x00"
        + bytes([len(service_id)])
        + service_id
        + b"\x04_tid\x00"
        + bytes([len(transaction_id)])
        + transaction_id
    )


def _sood_discover(
    *,
    core_id: str | None = None,
    timeout: float = 2.0,
    first_only: bool = False,
) -> list[DiscoveredRoonCore]:
    """Send a fresh-TID SOOD UDP multicast/broadcast query and collect Roon Cores."""
    msg = _build_sood_query()
    seen: set[tuple[str, int]] = set()
    cores: list[DiscoveredRoonCore] = []

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 32)
        try:
            sock.sendto(msg, (SOOD_MULTICAST_IP, SOOD_PORT))
        except OSError as err:
            LOGGER.debug("SOOD multicast send failed: %s", err)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.sendto(msg, ("<broadcast>", SOOD_PORT))
        except OSError as err:
            LOGGER.debug("SOOD broadcast send failed: %s", err)

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(remaining)
            try:
                data, server = sock.recvfrom(2048)
            except socket.timeout:
                break
            except OSError as err:
                LOGGER.debug("SOOD recv error: %s", err)
                break

            try:
                parsed = SOODMessage(data).as_dictionary
                props = parsed.get("properties", {})
                raw_port = props.get("http_port")
                if raw_port is None:
                    continue
                host = str(server[0])
                port = int(raw_port)
                unique_id = str(props["unique_id"]) if props.get("unique_id") else None
            except (FormatException, KeyError, TypeError, ValueError) as err:
                LOGGER.debug("Ignoring malformed SOOD response: %s", err)
                continue

            if core_id is not None and unique_id != core_id:
                continue

            key = (host, port)
            if key not in seen:
                seen.add(key)
                cores.append(
                    DiscoveredRoonCore(host=host, port=port, core_id=unique_id)
                )
                if first_only:
                    break

    return cores


def discover_roon_cores(
    core_id: str | None = None,
    *,
    timeout: float = 2.0,
    first_only: bool = False,
    discovery_factory: Callable[[str | None], Any] | None = None,
) -> list[DiscoveredRoonCore]:
    """Discover Roon Cores advertising via SOOD UDP multicast on the LAN."""
    if discovery_factory is None:
        return _sood_discover(core_id=core_id, timeout=timeout, first_only=first_only)

    discovery = discovery_factory(core_id)
    try:
        entries = discovery.all() or []
    finally:
        discovery.stop()

    seen: set[tuple[str, int]] = set()
    cores: list[DiscoveredRoonCore] = []
    for entry in entries:
        if not entry or len(entry) < 2:
            continue
        host = str(entry[0])
        port = int(entry[1])
        key = (host, port)
        if key not in seen:
            seen.add(key)
            cores.append(DiscoveredRoonCore(host=host, port=port, core_id=core_id))
            if first_only:
                break
    return cores


class _ExtensionRoonWebSocket(RoonApiWebSocket):
    """RoonApiWebSocket subclass adding UTF-8 MOO support for settings and status services."""

    def __init__(
        self,
        host: str,
        extension_services: RoonExtensionServices | None = None,
        on_close_callback: Callable[[], None] | None = None,
    ) -> None:
        self._extension_services = extension_services
        self._on_close_callback = on_close_callback
        self._send_lock = threading.Lock()
        super().__init__(host)
        if self._extension_services is not None:
            self._extension_services.bind_transport(
                self.send_continue_named, self.send_complete_utf8
            )

    def _send_binary(self, payload: bytes) -> None:
        with self._send_lock:
            if not self.connected or self._socket is None:
                return
            self._socket.send(payload, 0x2)

    def send_continue_named(
        self, request_id: int, name: str, body: dict[str, Any]
    ) -> None:
        body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        header = (
            f"MOO/1 CONTINUE {name}\n"
            f"Request-Id: {request_id}\n"
            f"Content-Length: {len(body_bytes)}\n"
            f"Content-Type: application/json\n\n"
        ).encode("utf-8")
        self._send_binary(header + body_bytes)

    def send_complete_utf8(
        self, request_id: int, name: str, body: dict[str, Any] | None = None
    ) -> None:
        if body is not None:
            body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            header = (
                f"MOO/1 COMPLETE {name}\n"
                f"Request-Id: {request_id}\n"
                f"Content-Length: {len(body_bytes)}\n"
                f"Content-Type: application/json\n\n"
            ).encode("utf-8")
            packet = header + body_bytes
        else:
            packet = f"MOO/1 COMPLETE {name}\nRequest-Id: {request_id}\n\n".encode(
                "utf-8"
            )
        self._send_binary(packet)

    def send_request(
        self,
        command: str,
        body: Any = None,
        content_type: str = "application/json",
        header_type: str = "REQUEST",
    ) -> int | bool:
        with self._send_lock:
            if not self.connected:
                LOGGER.debug("Socket not connected yet for request %s", command)
                return False
            request_id = self._requestid
            self._requestid += 1
            self._results[request_id] = None
            if body is None:
                packet = (
                    f"MOO/1 {header_type} {command}\nRequest-Id: {request_id}\n\n"
                ).encode("utf-8")
            else:
                body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
                header = (
                    f"MOO/1 {header_type} {command}\n"
                    f"Request-Id: {request_id}\n"
                    f"Content-Length: {len(body_bytes)}\n"
                    f"Content-Type: {content_type}\n\n"
                ).encode("utf-8")
                packet = header + body_bytes
            self._socket.send(packet, 0x2)
            return request_id

    def send_complete(self, request_id: int, name: str, body: Any = "") -> None:
        self.send_complete_utf8(request_id, name, body if body != "" else None)

    def send_continue(self, request_id: int, body: dict[str, Any]) -> None:
        self.send_continue_named(request_id, "Changed", body)

    def on_close(
        self, w_socket: Any, close_status_code: Any, close_msg: Any
    ) -> None:
        if self._extension_services is not None:
            self._extension_services.clear_subscriptions()
        if self._on_close_callback is not None:
            try:
                self._on_close_callback()
            except Exception as err:
                LOGGER.debug("Error in WebSocket close callback: %s", err)
        super().on_close(w_socket, close_status_code, close_msg)

    def on_message(self, w_socket: Any, message: Any = None) -> None:
        raw = w_socket if message is None else message
        # Upstream roonapi does `if not message: message = w_socket` (legacy v0.49
        # websocket-client hack), which crashes with AttributeError when an empty
        # frame (b"" / "") arrives. Ignore empty or non-payload frames cleanly.
        if not raw:
            return
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if not isinstance(raw, (bytes, bytearray)):
            return
        if self._extension_services is not None:
            try:
                text = raw.decode("utf-8")
                header_part, _, body_part = text.partition("\n\n")
                lines = header_part.split("\n")
                first_line = lines[0] if lines else ""
                is_settings = f"{SERVICE_SETTINGS}/" in first_line
                is_status = f"{SERVICE_STATUS}/" in first_line
                if is_settings or is_status:
                    req_id: int | None = None
                    for line in lines[1:]:
                        if line.startswith("Request-Id:"):
                            req_id = int(line.split(":", 1)[1].strip())
                            break
                    if req_id is not None:
                        method = first_line.rsplit("/", 1)[-1].strip()
                        parsed_body: Any = {}
                        if body_part.strip():
                            parsed_body = json.loads(body_part)
                        if is_settings:
                            self._extension_services.handle_settings_request(
                                method, req_id, parsed_body
                            )
                        else:
                            self._extension_services.handle_status_request(
                                method, req_id, parsed_body
                            )
                        return
            except Exception:
                LOGGER.exception("Error handling Roon extension service message")
                return
        super().on_message(w_socket, raw)


class _ExtensionRoonApi(RoonApi):
    """RoonApi subclass advertising com.roonlabs.settings:1 and com.roonlabs.status:1."""

    def __init__(
        self,
        appinfo: dict[str, str],
        token: str | None,
        host: str,
        port: int,
        blocking_init: bool = True,
        extension_services: RoonExtensionServices | None = None,
        on_disconnect: Callable[[], None] | None = None,
        on_registered: Callable[[], None] | None = None,
    ) -> None:
        self._extension_services = extension_services
        self._on_disconnect = on_disconnect
        self._on_registered = on_registered
        super().__init__(appinfo, token, host, port, blocking_init=blocking_init)

    def _server_setup(self, host: str, port: int) -> None:
        LOGGER.debug("Connecting to Roon server %s:%s", host, port)
        ws_address = f"ws://{host}:{port}/api"
        self._host = host
        self._port = port
        self._roonsocket = _ExtensionRoonWebSocket(
            ws_address,
            extension_services=self._extension_services,
            on_close_callback=self._on_disconnect,
        )
        self._roonsocket.register_connected_callback(self._socket_connected)
        self._roonsocket.register_registered_calback(self._server_registered)
        self._roonsocket.register_volume_controls_callback(
            self._on_volume_control_request
        )
        self._roonsocket.start()

    def _socket_connected(self) -> None:
        LOGGER.debug("Connection with Roon WebSocket (re)created.")
        self.ready = False
        self._volume_controls_request_id = None
        # Clear cached zone/output dictionaries on reconnect so zones that vanished
        # during a Roon Core restart do not linger as stale entries.
        self._zones = {}
        self._outputs = {}
        appinfo = self._appinfo.copy()
        appinfo["required_services"] = [SERVICE_TRANSPORT, SERVICE_BROWSE]
        appinfo["provided_services"] = (
            [SERVICE_PING, SERVICE_SETTINGS, SERVICE_STATUS]
            if self._extension_services is not None
            else [SERVICE_PING]
        )
        if self._token:
            appinfo["token"] = self._token
        self._roonsocket.send_request(f"{SERVICE_REGISTRY}/register", appinfo)

    def _server_registered(self, reginfo: dict[str, Any]) -> None:
        if self._on_registered is not None:
            try:
                self._on_registered()
            except Exception as err:
                LOGGER.debug("Error in Roon registered callback: %s", err)
        super()._server_registered(reginfo)

    def _get_zones(self) -> dict[str, Any]:
        if not self.ready:
            return {}
        return super()._get_zones()

    def _get_outputs(self) -> dict[str, Any]:
        if not self.ready:
            return {}
        return super()._get_outputs()


class RoonMonitor:
    """Manages connection to Roon Core, zone subscriptions, and cover art fetching."""

    def __init__(
        self,
        config: RoonConfig,
        *,
        http_client: httpx.Client | None = None,
        discovery_factory: Callable[[str | None], Any] | None = None,
        api_factory: Callable[..., Any] | None = None,
        extension_services: RoonExtensionServices | None = None,
    ) -> None:
        self._config = config
        self._store = RoonStateStore(config.state_file)
        self._discovery_factory = discovery_factory
        self._api_factory = api_factory
        self._extension_services = extension_services
        self._owns_http_client = http_client is None
        self._http = http_client or httpx.Client(
            timeout=config.image_fetch_timeout_seconds
        )
        self._roon: Any | None = None
        self._host: str | None = None
        self._port: int | None = None
        self._active_zone_id: str | None = None
        self._on_snapshot: Callable[[ZoneSnapshot], None] | None = None
        self._on_queue: Callable[[str, list[QueueItem]], None] | None = None
        self._queue_zone_id: str | None = None
        self._queue_socket: Any | None = None
        self._queue_items: list[QueueItem] = []
        self._known_zone_names: tuple[str, ...] = ()
        self._lock = threading.RLock()
        self._closed = False

    @property
    def host(self) -> str | None:
        return self._host

    @property
    def port(self) -> int | None:
        return self._port

    @property
    def core_name(self) -> str | None:
        if self._roon is None:
            return None
        return getattr(self._roon, "core_name", None)

    def _resolve_server(self, saved: SavedRoonState) -> tuple[str, int]:
        if self._config.core_host and self._config.core_port:
            return self._config.core_host, self._config.core_port

        if self._config.core_host:
            # Try discovery to learn the actual port for the specified host.
            cores = discover_roon_cores(None, discovery_factory=self._discovery_factory)
            for core in cores:
                if core.host == self._config.core_host:
                    return core.host, core.port
            return self._config.core_host, DEFAULT_ROON_PORT

        cores = discover_roon_cores(None, discovery_factory=self._discovery_factory)
        if saved.core_id:
            for core in cores:
                if core.core_id == saved.core_id:
                    return core.host, core.port
        if cores:
            return cores[0].host, cores[0].port

        if saved.host and saved.port:
            LOGGER.warning(
                "Roon UDP discovery found no servers; falling back to saved core %s:%s",
                saved.host,
                saved.port,
            )
            return saved.host, saved.port

        raise RuntimeError(
            "Could not discover a Roon Core on the local network. "
            "Ensure Roon Server is running on the same LAN or configure roon.core_host."
        )

    def connect(
        self,
        *,
        stop_event: threading.Event | None = None,
        on_waiting_approval: Callable[[], None] | None = None,
        approval_timeout_seconds: float | None = None,
    ) -> None:
        """Connect to Roon Core and wait for extension approval if needed."""
        saved = self._store.load()
        host, port = self._resolve_server(saved)
        self._host = host
        self._port = port
        self._closed = False

        LOGGER.info("Connecting to Roon Core at %s:%s", host, port)
        # When we already have a saved pairing token, blocking_init=True lets roonapi
        # finish its WebSocket handshake cleanly before fetching initial zones (avoiding
        # premature "Connection is not (yet) ready!" errors and empty zone caches).
        # On first-time pairing (no token), keep blocking_init=False so we can display
        # approval instructions and stay interruptible via Ctrl+C.
        use_blocking_init = bool(saved.token) and stop_event is None and approval_timeout_seconds is None
        if self._api_factory is not None:
            self._roon = self._api_factory(
                self._config.appinfo,
                saved.token,
                host,
                port,
                blocking_init=use_blocking_init,
            )
        else:
            self._roon = _ExtensionRoonApi(
                self._config.appinfo,
                saved.token,
                host,
                port,
                blocking_init=use_blocking_init,
                extension_services=self._extension_services,
                on_disconnect=self._reset_queue_subscription,
                on_registered=self._reset_queue_subscription,
            )

        start = time.monotonic()
        notified_approval = False

        while not getattr(self._roon, "ready", False):
            if stop_event is not None and stop_event.is_set():
                self.close()
                raise InterruptedError("Roon connection cancelled during startup.")
            elapsed = time.monotonic() - start
            if approval_timeout_seconds is not None and elapsed >= approval_timeout_seconds:
                self.close()
                raise TimeoutError(
                    f"Timed out after {approval_timeout_seconds:.0f}s waiting for Roon Core approval."
                )
            if not notified_approval and (saved.token is None or elapsed >= 2.0):
                notified_approval = True
                LOGGER.warning(
                    "Waiting for authorization in Roon: open Roon -> Settings -> Extensions -> "
                    "Enable '%s'.",
                    self._config.display_name,
                )
                if on_waiting_approval is not None:
                    on_waiting_approval()
            time.sleep(0.1)

        # Ensure full initial zones are populated even when blocking_init=False raced
        # ahead of the WebSocket handshake or received a partial zones_seek_changed stub.
        self._refresh_initial_zones()

        token = getattr(self._roon, "token", None) or saved.token
        core_id = getattr(self._roon, "core_id", None) or saved.core_id
        self._store.save(
            SavedRoonState(
                core_id=core_id,
                host=host,
                port=port,
                token=token,
            )
        )
        LOGGER.info(
            "Connected to Roon Core '%s' (%s:%s)",
            self.core_name or core_id or "Roon",
            host,
            port,
        )

    def _refresh_initial_zones(self) -> None:
        """Populate full zone metadata after RoonApi becomes ready."""
        if self._roon is None:
            return
        existing = getattr(self._roon, "zones", None) or {}
        has_full_zone = any(
            isinstance(z, Mapping) and ("display_name" in z or "state" in z)
            for z in existing.values()
        )
        if has_full_zone:
            return
        get_zones = getattr(self._roon, "_get_zones", None)
        if callable(get_zones):
            try:
                fetched = get_zones()
                if isinstance(fetched, dict) and fetched:
                    self._roon._zones = fetched
            except Exception as err:
                LOGGER.debug("Failed to refresh initial Roon zones: %s", err)
        get_outputs = getattr(self._roon, "_get_outputs", None)
        if callable(get_outputs) and not getattr(self._roon, "outputs", None):
            try:
                fetched_outputs = get_outputs()
                if isinstance(fetched_outputs, dict) and fetched_outputs:
                    self._roon._outputs = fetched_outputs
            except Exception as err:
                LOGGER.debug("Failed to refresh initial Roon outputs: %s", err)

    def list_zones(self) -> list[ZoneSnapshot]:
        """Return all zones currently reported by the connected Roon Core."""
        if self._roon is None:
            raise RuntimeError("RoonMonitor is not connected.")
        zones = self._roon.zones or {}
        snapshots = [parse_zone_snapshot(zid, zdata) for zid, zdata in zones.items()]
        return sorted(snapshots, key=lambda snap: snap.zone_name.lower())

    def get_target_snapshot(
        self, *, changed_ids: Sequence[str] | None = None
    ) -> ZoneSnapshot | None:
        """Return the current snapshot for the configured (or auto-followed) zone."""
        if self._roon is None:
            raise RuntimeError("RoonMonitor is not connected.")
        zones = self._roon.zones or {}
        if self._config.is_auto_zone:
            selected = select_active_zone(
                zones,
                preferred_zone_id=self._active_zone_id,
                changed_ids=changed_ids,
            )
            self._active_zone_id = selected.zone_id if selected is not None else None
            return selected
        return find_zone_by_name(zones, self._config.zone_name)

    def set_zone_name(self, zone_name: str) -> None:
        """Update the monitored zone live (empty or '*' enables auto-follow)."""
        with self._lock:
            self._config = self._config.model_copy(update={"zone_name": zone_name})
            self._active_zone_id = None
            on_snapshot = self._on_snapshot
        if on_snapshot is not None and self._roon is not None and not self._closed:
            self._emit_current(on_snapshot)

    def _reset_queue_subscription(self) -> None:
        """Clear cached queue subscription state when the Roon WebSocket drops or reconnects."""
        with self._lock:
            self._queue_zone_id = None
            self._queue_socket = None
            self._queue_items = []

    def _ensure_queue_subscription(self, zone_id: str | None) -> None:
        """Keep a single subscribe_queue subscription aligned with the active zone."""
        roonsocket = getattr(self._roon, "_roonsocket", None) if self._roon is not None else None
        with self._lock:
            on_queue = self._on_queue
            prev_zone = self._queue_zone_id
            prev_socket = self._queue_socket
        if on_queue is None or self._roon is None or self._closed:
            return

        target_zid = zone_id or None
        same_socket = roonsocket is prev_socket
        if target_zid == prev_zone and same_socket:
            return

        if prev_zone is not None and roonsocket is not None and same_socket:
            try:
                roonsocket.unsubscribe(SERVICE_TRANSPORT, "queue")
            except Exception as err:
                LOGGER.debug("Error unsubscribing previous queue: %s", err)

        with self._lock:
            self._queue_zone_id = target_zid
            self._queue_socket = roonsocket if target_zid is not None else None
            self._queue_items = []

        if target_zid is None:
            return

        def _handle_queue_msg(body: Any) -> None:
            if self._closed:
                return
            with self._lock:
                if self._queue_zone_id != target_zid:
                    return
                self._queue_items = apply_queue_message(self._queue_items, body)
                snapshot_items = list(self._queue_items)
            on_queue(target_zid, snapshot_items)

        if roonsocket is not None:
            roonsocket.subscribe(
                SERVICE_TRANSPORT,
                "queue",
                _handle_queue_msg,
                {"zone_or_output_id": target_zid, "max_item_count": 10},
            )
        elif hasattr(self._roon, "register_queue_callback"):
            self._roon.register_queue_callback(
                _handle_queue_msg, zone_or_output_id=target_zid
            )

    def _emit_current(
        self,
        on_snapshot: Callable[[ZoneSnapshot], None],
        changed_ids: Sequence[str] | None = None,
    ) -> None:
        if self._closed or self._roon is None:
            return
        snapshot = self.get_target_snapshot(changed_ids=changed_ids)
        if snapshot is None:
            with self._lock:
                zone_label = "" if self._config.is_auto_zone else self._config.zone_name
            snapshot = ZoneSnapshot(
                zone_id="",
                zone_name=zone_label,
                state=PlaybackState.STOPPED,
                track=None,
            )
        self._ensure_queue_subscription(snapshot.zone_id or None)
        on_snapshot(snapshot)

    def subscribe(
        self,
        on_snapshot: Callable[[ZoneSnapshot], None],
        *,
        on_seek: Callable[[str, int | None, int | None], None] | None = None,
        on_queue: Callable[[str, list[QueueItem]], None] | None = None,
    ) -> None:
        """Subscribe to zone state changes (plus optional seek and queue updates) from Roon Core."""
        if self._roon is None:
            raise RuntimeError("RoonMonitor is not connected.")

        with self._lock:
            self._on_snapshot = on_snapshot
            self._on_queue = on_queue
            self._queue_zone_id = None
            self._queue_socket = None
            self._queue_items = []
            self._known_zone_names = tuple(z.zone_name for z in self.list_zones())

        def _callback(event: str, changed_ids: list[str]) -> None:
            if self._closed:
                return
            LOGGER.debug("Roon event=%s changed_ids=%s", event, changed_ids)
            if self._extension_services is not None:
                current_names = tuple(z.zone_name for z in self.list_zones())
                with self._lock:
                    changed_list = current_names != self._known_zone_names
                    if changed_list:
                        self._known_zone_names = current_names
                if changed_list:
                    self._extension_services.push_settings_update()
            self._emit_current(on_snapshot, changed_ids=changed_ids)

        self._roon.register_state_callback(_callback, event_filter=["zones_changed"])

        if on_seek is not None:
            def _seek_callback(_event: str, changed_ids: list[str]) -> None:
                if self._closed or self._roon is None:
                    return
                zones = self._roon.zones or {}
                for zid in changed_ids:
                    zdata = zones.get(zid)
                    if not isinstance(zdata, Mapping):
                        continue
                    raw_seek = zdata.get("seek_position")
                    np = zdata.get("now_playing")
                    if raw_seek is None and isinstance(np, Mapping):
                        raw_seek = np.get("seek_position")
                    raw_len = np.get("length") if isinstance(np, Mapping) else None
                    seek_val = (
                        int(raw_seek)
                        if isinstance(raw_seek, (int, float))
                        and not isinstance(raw_seek, bool)
                        else None
                    )
                    len_val = (
                        int(raw_len)
                        if isinstance(raw_len, (int, float))
                        and not isinstance(raw_len, bool)
                        else None
                    )
                    if seek_val is not None:
                        on_seek(str(zid), seek_val, len_val)

            self._roon.register_state_callback(
                _seek_callback, event_filter=["zones_seek_changed"]
            )

        self._emit_current(on_snapshot)

    def build_image_url(self, image_key: str) -> str:
        """Construct the Roon Core HTTP image URL for an image_key."""
        size = self._config.image_fetch_size
        if self._roon is not None and hasattr(self._roon, "get_image"):
            return str(
                self._roon.get_image(image_key, scale="fit", width=size, height=size)
            )
        if not (self._host and self._port):
            raise RuntimeError("RoonMonitor has no resolved host/port for image URLs.")
        return (
            f"http://{self._host}:{self._port}/api/image/{image_key}"
            f"?scale=fit&width={size}&height={size}"
        )

    def fetch_image(self, image_key: str) -> bytes | None:
        """Download cover art bytes from the Roon Core HTTP image API."""
        url = self.build_image_url(image_key)
        for attempt in range(2):
            try:
                response = self._http.get(url)
                if response.status_code == 200 and response.content:
                    return response.content
                LOGGER.warning(
                    "Roon image fetch failed (status=%s, url=%s)",
                    response.status_code,
                    url,
                )
                return None
            except httpx.HTTPError as err:
                if attempt == 0:
                    LOGGER.debug("Retrying Roon image fetch after error: %s", err)
                    continue
                LOGGER.warning("Failed to fetch Roon image %s: %s", image_key, err)
                return None
        return None

    def close(self) -> None:
        """Close the Roon WebSocket connection and HTTP client."""
        self._closed = True
        if self._roon is not None:
            try:
                self._roon.stop()
            except Exception as err:
                LOGGER.debug("Error stopping RoonApi: %s", err)
            self._roon = None
        if self._owns_http_client:
            self._http.close()
