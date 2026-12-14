"""Tests for the embedded threaded HTTP frame server."""

from __future__ import annotations

import httpx

from roon_cover_display.http_server import FrameServer, detect_lan_ip


def test_frame_server_serves_frames_head_preview_and_health() -> None:
    server = FrameServer(bind_host="127.0.0.1", port=0, advertise_host="127.0.0.1")
    server.start()
    try:
        assert server.port > 0

        # Before any frame is published
        r_health = httpx.get(f"{server.base_url}/health")
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "ok"
        assert r_health.json()["frame_id"] is None

        r_preview_empty = httpx.get(server.preview_url)
        assert r_preview_empty.status_code == 404

        # Publish frame 1
        frame_1 = b"\xff\xd8\xff\xe0fake-jpeg-1"
        url_1 = server.update_frame(frame_1)
        assert url_1.startswith(f"{server.base_url}/frame/1-")
        assert url_1.endswith(".jpg")

        r_get = httpx.get(url_1)
        assert r_get.status_code == 200
        assert r_get.content == frame_1
        assert r_get.headers["content-type"] == "image/jpeg"
        assert "no-store" in r_get.headers["cache-control"]

        r_head = httpx.head(url_1)
        assert r_head.status_code == 200
        assert r_head.headers["content-length"] == str(len(frame_1))
        assert r_head.content == b""

        # Same bytes published again still gets a fresh monotonic URL to bust Cast cache
        url_2 = server.update_frame(frame_1)
        assert url_2 != url_1
        assert url_2.startswith(f"{server.base_url}/frame/2-")

        # /preview.jpg returns latest frame
        frame_3 = b"\xff\xd8\xff\xe0fake-jpeg-3"
        server.update_frame(frame_3)
        r_preview = httpx.get(server.preview_url)
        assert r_preview.status_code == 200
        assert r_preview.content == frame_3

        # Unknown frame returns 404
        r_missing = httpx.get(f"{server.base_url}/frame/nonexistent.jpg")
        assert r_missing.status_code == 404

        r_health_2 = httpx.get(f"{server.base_url}/health")
        assert r_health_2.status_code == 200
        assert r_health_2.json()["frame_id"].startswith("3-")
    finally:
        server.stop()


def test_detect_lan_ip_returns_valid_ipv4() -> None:
    ip = detect_lan_ip("127.0.0.1")
    parts = ip.split(".")
    assert len(parts) == 4
    assert all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


def test_frame_server_web_ui_covers_and_sse_events() -> None:
    import threading

    server = FrameServer(bind_host="127.0.0.1", port=0, advertise_host="127.0.0.1")
    server.start()
    try:
        # Web HTML display page
        r_html = httpx.get(server.web_display_url)
        assert r_html.status_code == 200
        assert "text/html" in r_html.headers["content-type"]
        assert "EventSource" in r_html.text

        # Raw album cover endpoint
        cover_url = server.put_cover("album42", b"\xff\xd8\xff\xe0cover-data")
        assert cover_url == f"{server.base_url}/cover/album42.jpg"
        r_cov = httpx.get(cover_url)
        assert r_cov.status_code == 200
        assert r_cov.content == b"\xff\xd8\xff\xe0cover-data"
        assert "immutable" in r_cov.headers["cache-control"]
        assert httpx.get(f"{server.base_url}/cover/missing.jpg").status_code == 404

        # Publish state and verify /api/state
        server.publish_web_state(
            {
                "state": "playing",
                "title": "So What",
                "artist": "Miles Davis",
                "album": "Kind of Blue",
                "zone_name": "Pixel 10",
                "image_key": "album42",
                "cover_url": cover_url,
                "seek_position": 10,
                "length_seconds": 562,
            }
        )
        r_state = httpx.get(f"{server.base_url}/api/state")
        assert r_state.status_code == 200
        assert r_state.json()["title"] == "So What"

        # Stream SSE events: initial state + live seek update
        received: list[str] = []
        connected = threading.Event()

        def _read_sse() -> None:
            with httpx.stream("GET", f"{server.base_url}/events", timeout=5.0) as resp:
                assert resp.status_code == 200
                assert "text/event-stream" in resp.headers["content-type"]
                connected.set()
                for line in resp.iter_lines():
                    if line:
                        received.append(line)
                    if len(received) >= 4:
                        break

        t = threading.Thread(target=_read_sse, daemon=True)
        t.start()
        assert connected.wait(timeout=2.0)
        server.publish_seek(42, 562)
        t.join(timeout=3.0)

        joined = "\n".join(received)
        assert "event: state" in joined
        assert "So What" in joined
        assert "event: seek" in joined
        assert '"seek_position": 42' in joined
    finally:
        server.stop()
