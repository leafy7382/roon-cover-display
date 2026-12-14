"""Embedded threaded HTTP server serving rendered frames, album covers, and live Web/SSE UI."""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import socket
import threading
import time
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlparse

from roon_cover_display.web_ui import WEB_DISPLAY_HTML

LOGGER = logging.getLogger(__name__)
_WEB_DISPLAY_BYTES = WEB_DISPLAY_HTML.encode("utf-8")


def detect_lan_ip(target_host: str | None = None, target_port: int = 8009) -> str:
    """Detect the local LAN IP address routed toward target_host."""
    probe_host = target_host or "8.8.8.8"
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((probe_host, target_port))
        ip = str(sock.getsockname()[0])
        if ip and not ip.startswith("0."):
            return ip
    except OSError as err:
        LOGGER.debug("UDP route probe to %s failed: %s", probe_host, err)
    finally:
        sock.close()

    try:
        hostname_ip = socket.gethostbyname(socket.gethostname())
        if hostname_ip and not hostname_ip.startswith("127."):
            return hostname_ip
    except OSError:
        pass
    return "127.0.0.1"


class FrameStore:
    """Thread-safe ring buffer of the most recent rendered JPEG frames."""

    def __init__(self, max_frames: int = 4) -> None:
        self._lock = threading.Lock()
        self._max_frames = max(1, max_frames)
        self._seq = 0
        self._frames: OrderedDict[str, bytes] = OrderedDict()
        self._latest_id: str | None = None

    def put(self, jpeg_bytes: bytes) -> str:
        digest = hashlib.sha256(jpeg_bytes).hexdigest()[:12]
        with self._lock:
            self._seq += 1
            frame_id = f"{self._seq}-{digest}"
            self._frames[frame_id] = jpeg_bytes
            self._frames.move_to_end(frame_id)
            while len(self._frames) > self._max_frames:
                self._frames.popitem(last=False)
            self._latest_id = frame_id
            return frame_id

    def get(self, frame_id: str) -> bytes | None:
        with self._lock:
            return self._frames.get(frame_id)

    def get_latest(self) -> tuple[str | None, bytes | None]:
        with self._lock:
            if self._latest_id is None:
                return None, None
            return self._latest_id, self._frames.get(self._latest_id)

    @property
    def latest_id(self) -> str | None:
        with self._lock:
            return self._latest_id


class CoverStore:
    """Thread-safe bounded LRU cache of raw album artwork bytes for the Web UI."""

    def __init__(self, max_covers: int = 32) -> None:
        self._lock = threading.Lock()
        self._max_covers = max(1, max_covers)
        self._covers: OrderedDict[str, bytes] = OrderedDict()

    def put(self, image_key: str, image_bytes: bytes) -> None:
        with self._lock:
            self._covers[image_key] = image_bytes
            self._covers.move_to_end(image_key)
            while len(self._covers) > self._max_covers:
                self._covers.popitem(last=False)

    def get(self, image_key: str) -> bytes | None:
        with self._lock:
            data = self._covers.get(image_key)
            if data is not None:
                self._covers.move_to_end(image_key)
            return data


class EventBroadcaster:
    """Thread-safe Server-Sent Events (SSE) pub-sub hub for live partial TV updates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[bytes | None]] = set()
        self._latest_state: dict[str, Any] = {
            "state": "stopped",
            "title": "Waiting for Roon…",
            "artist": "",
            "album": "",
            "zone_name": "",
            "image_key": None,
            "cover_url": None,
            "seek_position": None,
            "length_seconds": None,
            "show_paused_badge": True,
            "show_zone_name": True,
            "show_progress_bar": True,
            "show_queue": False,
            "queue_items": [],
            "queue_more_count": 0,
        }
        self._closed = False

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._latest_state)

    @staticmethod
    def _format_sse(event_name: str, payload: dict[str, Any]) -> bytes:
        body = json.dumps(payload, ensure_ascii=False)
        return f"event: {event_name}\ndata: {body}\n\n".encode("utf-8")

    def _enqueue_all(self, packet: bytes) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(packet)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(packet)
                except queue.Full:
                    pass

    def publish_state(self, state: dict[str, Any]) -> None:
        with self._lock:
            self._latest_state = dict(state)
        self._enqueue_all(self._format_sse("state", state))

    def publish_seek(
        self, seek_position: int | None, length_seconds: int | None
    ) -> None:
        with self._lock:
            self._latest_state["seek_position"] = seek_position
            if length_seconds is not None:
                self._latest_state["length_seconds"] = length_seconds
            eff_len = self._latest_state.get("length_seconds")
        self._enqueue_all(
            self._format_sse(
                "seek",
                {
                    "seek_position": seek_position,
                    "length_seconds": eff_len,
                },
            )
        )

    def subscribe(self) -> tuple[queue.Queue[bytes | None], bytes]:
        q: queue.Queue[bytes | None] = queue.Queue(maxsize=32)
        with self._lock:
            initial = self._format_sse("state", self._latest_state)
            if self._closed:
                q.put_nowait(None)
            else:
                self._subscribers.add(q)
        return q, initial

    def unsubscribe(self, q: queue.Queue[bytes | None]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            subs = list(self._subscribers)
            self._subscribers.clear()
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        frame_store: FrameStore,
        cover_store: CoverStore,
        broadcaster: EventBroadcaster,
    ) -> None:
        self.frame_store = frame_store
        self.cover_store = cover_store
        self.broadcaster = broadcaster
        super().__init__(server_address, handler_cls)


class _FrameRequestHandler(BaseHTTPRequestHandler):
    server: _QuietThreadingHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        LOGGER.debug("HTTP %s - %s", self.address_string(), format % args)

    def _send_bytes(
        self,
        status: HTTPStatus,
        content_type: str,
        body: bytes,
        *,
        head_only: bool = False,
        cache_control: str = "no-store, no-cache, must-revalidate",
    ) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        self.end_headers()
        if not head_only and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _handle_sse(self) -> None:
        client_ip = self.client_address[0]
        LOGGER.info("Web display SSE client connected from %s", client_ip)
        q, initial = self.server.broadcaster.subscribe()
        try:
            self.send_response(int(HTTPStatus.OK))
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(initial)
            self.wfile.flush()
            while True:
                try:
                    chunk = q.get(timeout=15.0)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                if chunk is None:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.broadcaster.unsubscribe(q)
            LOGGER.debug("Web display SSE client disconnected: %s", client_ip)

    def _handle(self, *, head_only: bool) -> None:
        path = urlparse(self.path).path

        if path in ("/", "/display"):
            if not head_only:
                LOGGER.info("Served web display page to %s", self.client_address[0])
            self._send_bytes(
                HTTPStatus.OK,
                "text/html; charset=utf-8",
                _WEB_DISPLAY_BYTES,
                head_only=head_only,
            )
            return

        if path == "/events" and not head_only:
            self._handle_sse()
            return

        if path == "/api/state":
            payload = json.dumps(
                self.server.broadcaster.get_state(), ensure_ascii=False
            ).encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK, "application/json", payload, head_only=head_only
            )
            return

        if path == "/health":
            payload = json.dumps(
                {
                    "status": "ok",
                    "frame_id": self.server.frame_store.latest_id,
                    "timestamp": int(time.time()),
                }
            ).encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK, "application/json", payload, head_only=head_only
            )
            return

        if path.startswith("/cover/") and path.endswith(".jpg"):
            image_key = unquote(path[len("/cover/") : -len(".jpg")])
            data = self.server.cover_store.get(image_key)
            if data is None:
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    "text/plain; charset=utf-8",
                    b"Cover not found.\n",
                    head_only=head_only,
                )
                return
            if not head_only:
                LOGGER.info(
                    "Served album cover %s (%d bytes) to %s",
                    image_key,
                    len(data),
                    self.client_address[0],
                )
            content_type = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
            self._send_bytes(
                HTTPStatus.OK,
                content_type,
                data,
                head_only=head_only,
                cache_control="public, max-age=86400, immutable",
            )
            return

        if path == "/preview.jpg":
            _, data = self.server.frame_store.get_latest()
            if data is None:
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    "text/plain; charset=utf-8",
                    b"No frame rendered yet.\n",
                    head_only=head_only,
                )
                return
            self._send_bytes(
                HTTPStatus.OK, "image/jpeg", data, head_only=head_only
            )
            return

        if path.startswith("/frame/") and path.endswith(".jpg"):
            frame_id = path[len("/frame/") : -len(".jpg")]
            data = self.server.frame_store.get(frame_id)
            if data is None:
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    "text/plain; charset=utf-8",
                    b"Frame not found.\n",
                    head_only=head_only,
                )
                return
            if not head_only:
                LOGGER.info(
                    "Served frame %s (%d bytes) to %s",
                    frame_id,
                    len(data),
                    self.client_address[0],
                )
            self._send_bytes(
                HTTPStatus.OK, "image/jpeg", data, head_only=head_only
            )
            return

        self._send_bytes(
            HTTPStatus.NOT_FOUND,
            "text/plain; charset=utf-8",
            b"Not found.\n",
            head_only=head_only,
        )

    def do_GET(self) -> None:  # noqa: N802
        self._handle(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle(head_only=True)


class FrameServer:
    """Lifecycle wrapper around the threaded HTTP frame, cover, and SSE web display server."""

    def __init__(
        self,
        bind_host: str = "0.0.0.0",
        port: int = 8765,
        advertise_host: str | None = None,
    ) -> None:
        self._bind_host = bind_host
        self._requested_port = port
        self._explicit_advertise_host = advertise_host
        self._advertise_host = advertise_host
        self._store = FrameStore()
        self._covers = CoverStore()
        self._broadcaster = EventBroadcaster()
        self._httpd: _QuietThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def update_advertise_host(self, chromecast_ip: str | None = None) -> None:
        """Refresh the advertised LAN IP when switching Chromecast targets."""
        if self._explicit_advertise_host:
            return
        if self._bind_host not in ("0.0.0.0", "::", ""):
            self._advertise_host = self._bind_host
        else:
            self._advertise_host = detect_lan_ip(chromecast_ip)

    def start(self, *, chromecast_ip: str | None = None) -> None:
        if self._httpd is not None:
            return
        if not self._advertise_host:
            self.update_advertise_host(chromecast_ip)
        self._httpd = _QuietThreadingHTTPServer(
            (self._bind_host, self._requested_port),
            _FrameRequestHandler,
            self._store,
            self._covers,
            self._broadcaster,
        )
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="frame-http-server",
            daemon=True,
        )
        self._thread.start()
        LOGGER.info(
            "Display HTTP server listening on %s:%s (advertising %s)",
            self._bind_host,
            self.port,
            self.base_url,
        )

    @property
    def port(self) -> int:
        if self._httpd is None:
            return self._requested_port
        return int(self._httpd.server_address[1])

    @property
    def advertise_host(self) -> str:
        return self._advertise_host or "127.0.0.1"

    @property
    def base_url(self) -> str:
        return f"http://{self.advertise_host}:{self.port}"

    @property
    def web_display_url(self) -> str:
        return f"{self.base_url}/"

    @property
    def preview_url(self) -> str:
        return f"{self.base_url}/preview.jpg"

    def update_frame(self, jpeg_bytes: bytes) -> str:
        """Store a newly rendered JPEG frame and return its cache-busting URL."""
        frame_id = self._store.put(jpeg_bytes)
        return f"{self.base_url}/frame/{frame_id}.jpg"

    def put_cover(self, image_key: str, image_bytes: bytes) -> str:
        """Store raw album cover art and return its stable URL for the Web UI."""
        self._covers.put(image_key, image_bytes)
        return f"{self.base_url}/cover/{image_key}.jpg"

    def publish_web_state(self, state: dict[str, Any]) -> str:
        """Broadcast updated track/display JSON state over SSE and return web display URL."""
        self._broadcaster.publish_state(state)
        return self.web_display_url

    def publish_seek(
        self, seek_position: int | None, length_seconds: int | None = None
    ) -> None:
        """Broadcast a lightweight seek-position update over SSE."""
        self._broadcaster.publish_seek(seek_position, length_seconds)

    def stop(self) -> None:
        self._broadcaster.close()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
