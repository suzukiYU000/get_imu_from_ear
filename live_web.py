#!/usr/bin/env python3
"""Local-only live telemetry web server.

The acquisition path publishes already-validated dictionaries to ``TelemetryHub``.
The hub fans them out without blocking the producer, while ``LiveWebServer`` serves
the dependency-free dashboard and a browser-native Server-Sent Events stream.
"""

from __future__ import annotations

import argparse
import json
import queue
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_WEB_ROOT = Path(__file__).resolve().parent / "web"
_EVENT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_STOP = object()


def format_sse(
    event: str,
    payload: dict[str, Any],
    event_id: int | None = None,
    *,
    retry_ms: int | None = None,
) -> bytes:
    """Serialize one dictionary as a complete UTF-8 SSE message."""
    if not _EVENT_NAME.fullmatch(event):
        raise ValueError("event must contain only letters, digits, '_' or '-'")
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dictionary")
    if event_id is not None and (isinstance(event_id, bool) or not isinstance(event_id, int)):
        raise TypeError("event_id must be an integer or None")
    if retry_ms is not None and (
        isinstance(retry_ms, bool) or not isinstance(retry_ms, int) or retry_ms < 0
    ):
        raise ValueError("retry_ms must be a non-negative integer or None")

    data = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    lines: list[str] = []
    if retry_ms is not None:
        lines.append(f"retry: {retry_ms}")
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    # Compact JSON has no literal newlines, but splitting here keeps this helper
    # correct if the encoder behavior is changed later.
    lines.extend(f"data: {line}" for line in data.splitlines() or [""])
    return ("\n".join(lines) + "\n\n").encode("utf-8")


@dataclass(frozen=True)
class SSEMessage:
    event: str
    payload: dict[str, Any]
    event_id: int
    encoded: bytes


class ClientLimitError(RuntimeError):
    """Raised when the local SSE client cap has been reached."""


class HubSubscription:
    """One bounded subscriber mailbox owned by ``TelemetryHub``."""

    def __init__(self, hub: "TelemetryHub", capacity: int) -> None:
        self._hub = hub
        self._queue: queue.Queue[SSEMessage | object] = queue.Queue(maxsize=capacity)
        self._closed = False
        self._close_lock = threading.Lock()
        self.dropped = 0

    def get(self, timeout: float | None = None) -> SSEMessage | None:
        """Return the next event, or ``None`` after the hub closes."""
        item = self._queue.get(timeout=timeout)
        if item is _STOP:
            return None
        if not isinstance(item, SSEMessage):  # defensive; only the hub writes here
            raise RuntimeError("unexpected subscriber queue item")
        return item

    def _offer(self, message: SSEMessage) -> None:
        try:
            self._queue.put_nowait(message)
            return
        except queue.Full:
            pass

        # Keep the newest telemetry. A slow browser can lose display frames, but
        # can never apply backpressure to Bluetooth reception or CSV recording.
        try:
            self._queue.get_nowait()
        except queue.Empty:
            pass
        try:
            self._queue.put_nowait(message)
        except queue.Full:
            # A consumer raced us and another publisher filled the slot. Dropping
            # this display-only event remains preferable to blocking the producer.
            pass
        self.dropped += 1

    def _signal_stop(self) -> None:
        try:
            self._queue.put_nowait(_STOP)
            return
        except queue.Full:
            pass
        try:
            self._queue.get_nowait()
        except queue.Empty:
            pass
        try:
            self._queue.put_nowait(_STOP)
        except queue.Full:
            pass

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._hub._unsubscribe(self)
        self._signal_stop()

    def __enter__(self) -> "HubSubscription":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class TelemetryHub:
    """Bounded, producer-nonblocking fan-out for live SSE telemetry."""

    def __init__(
        self,
        *,
        queue_size: int = 64,
        max_clients: int = 4,
        heartbeat_interval: float = 10.0,
    ) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be at least 1")
        if max_clients < 1:
            raise ValueError("max_clients must be at least 1")
        if heartbeat_interval <= 0:
            raise ValueError("heartbeat_interval must be positive")
        self.queue_size = queue_size
        self.max_clients = max_clients
        self.heartbeat_interval = heartbeat_interval
        self._lock = threading.Lock()
        self._subscribers: set[HubSubscription] = set()
        self._event_sequence = 0
        self._published = 0
        self._closed = False
        self._latest_sample: SSEMessage | None = None
        self._last_sample_monotonic: float | None = None

    def subscribe(self) -> HubSubscription:
        with self._lock:
            if self._closed:
                raise RuntimeError("telemetry hub is closed")
            if len(self._subscribers) >= self.max_clients:
                raise ClientLimitError(
                    f"at most {self.max_clients} SSE clients are allowed"
                )
            subscription = HubSubscription(self, self.queue_size)
            self._subscribers.add(subscription)
            latest = self._latest_sample
        if latest is not None:
            subscription._offer(latest)
        return subscription

    def _unsubscribe(self, subscription: HubSubscription) -> None:
        with self._lock:
            self._subscribers.discard(subscription)

    def publish(
        self,
        event: str,
        payload: dict[str, Any],
        event_id: int | None = None,
    ) -> SSEMessage:
        """Publish to every subscriber without waiting for a client mailbox."""
        if not isinstance(payload, dict):
            raise TypeError("payload must be a dictionary")
        with self._lock:
            if self._closed:
                raise RuntimeError("telemetry hub is closed")
            if event_id is None:
                self._event_sequence += 1
                message_id = self._event_sequence
            else:
                if isinstance(event_id, bool) or not isinstance(event_id, int):
                    raise TypeError("event_id must be an integer or None")
                message_id = event_id
                self._event_sequence = max(self._event_sequence, event_id)

            payload_copy = dict(payload)
            encoded = format_sse(event, payload_copy, message_id)
            message = SSEMessage(event, payload_copy, message_id, encoded)
            subscribers = tuple(self._subscribers)
            self._published += 1
            if event == "sample":
                self._latest_sample = message
                self._last_sample_monotonic = time.monotonic()

        for subscription in subscribers:
            subscription._offer(message)
        return message

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            age_ms = (
                None
                if self._last_sample_monotonic is None
                else max(0.0, (time.monotonic() - self._last_sample_monotonic) * 1000.0)
            )
            return {
                "status": "closed" if self._closed else "ok",
                "clients": len(self._subscribers),
                "maxClients": self.max_clients,
                "queueSize": self.queue_size,
                "publishedEvents": self._published,
                "lastSampleAgeMs": age_ms,
            }

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscribers = tuple(self._subscribers)
            self._subscribers.clear()
        for subscription in subscribers:
            subscription._signal_stop()


class _LoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 8

    def __init__(
        self,
        server_address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        *,
        hub: TelemetryHub,
        index_html: bytes,
    ) -> None:
        if server_address[0] != DEFAULT_HOST:
            raise ValueError("live web server must bind exactly to 127.0.0.1")
        self.hub = hub
        self.index_html = index_html
        self.ready = threading.Event()
        self.shutdown_requested = threading.Event()
        self.shutdown_lock = threading.Lock()
        super().__init__(server_address, handler)

    def service_actions(self) -> None:
        # Signals that serve_forever has entered its polling loop. This makes a
        # subsequent shutdown call safe and keeps start/stop deterministic.
        self.ready.set()

    def handle_error(
        self, request: socket.socket, client_address: tuple[str, int]
    ) -> None:
        # Browsers routinely reset keep-alive/SSE sockets while reloading or
        # closing a tab.  ``socketserver`` otherwise prints a full traceback to
        # the acquisition terminal even though no application error occurred.
        error = sys.exc_info()[1]
        if isinstance(
            error,
            (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, TimeoutError),
        ):
            return
        super().handle_error(request, client_address)


class _LiveRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "IMULiveWeb/1.0"

    @property
    def live_server(self) -> _LoopbackHTTPServer:
        server = self.server
        if not isinstance(server, _LoopbackHTTPServer):
            raise RuntimeError("handler attached to an unexpected server")
        return server

    def log_message(self, _format: str, *args: object) -> None:
        # A 25 Hz SSE stream should not add terminal noise. Acquisition logging
        # remains owned by the acquisition application.
        del args

    def _security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), usb=(), bluetooth=()",
        )
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; connect-src 'self'; img-src data:; "
            "font-src 'none'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'none'",
        )

    def _send_bytes(
        self,
        status: HTTPStatus,
        body: bytes,
        content_type: str,
        *,
        extra_headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.send_response(status)
        self._security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _host_is_loopback(self) -> bool:
        host = self.headers.get("Host", "")
        return not host or host == DEFAULT_HOST or host.startswith(f"{DEFAULT_HOST}:")

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.client_address[0] != DEFAULT_HOST or not self._host_is_loopback():
            self._send_json(HTTPStatus.MISDIRECTED_REQUEST, {"error": "loopback only"})
            return

        path = urlsplit(self.path).path
        if path == "/":
            self._send_bytes(
                HTTPStatus.OK,
                self.live_server.index_html,
                "text/html; charset=utf-8",
            )
            return
        if path == "/health":
            self._send_json(HTTPStatus.OK, self.live_server.hub.snapshot())
            return
        if path == "/events":
            self._serve_events()
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self.close_connection = True
        if self.client_address[0] != DEFAULT_HOST or not self._host_is_loopback():
            self._send_json(HTTPStatus.MISDIRECTED_REQUEST, {"error": "loopback only"})
            return

        path = urlsplit(self.path).path
        if path != "/shutdown":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return

        # A custom confirmation header prevents an unrelated web page from
        # stopping this loopback service with a plain HTML form. Browsers also
        # withhold this header cross-origin unless a CORS preflight succeeds;
        # this server deliberately implements no CORS preflight.
        if self.headers.get("X-IMU-Shutdown") != "confirm":
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "confirmation required"})
            return
        request_origin = self.headers.get("Origin")
        expected_origin = f"http://{self.headers.get('Host', DEFAULT_HOST)}"
        if request_origin is not None and request_origin.rstrip("/") != expected_origin:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "same origin required"})
            return
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if fetch_site not in (None, "none", "same-origin"):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "same origin required"})
            return

        if self.headers.get("Transfer-Encoding") is not None or self.headers.get(
            "Content-Length", "0"
        ) != "0":
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "request body not allowed"})
            return

        with self.live_server.shutdown_lock:
            first_request = not self.live_server.shutdown_requested.is_set()
            if first_request:
                try:
                    self.live_server.hub.publish(
                        "status",
                        {"state": "stopping", "message": "終了処理を開始しました"},
                    )
                except RuntimeError:
                    pass
            self.live_server.shutdown_requested.set()
        self._send_json(HTTPStatus.ACCEPTED, {"status": "stopping"})

    def _serve_events(self) -> None:
        try:
            subscription = self.live_server.hub.subscribe()
        except ClientLimitError as exc:
            self._send_bytes(
                HTTPStatus.SERVICE_UNAVAILABLE,
                json.dumps({"error": str(exc)}, separators=(",", ":")).encode(),
                "application/json; charset=utf-8",
                extra_headers=(("Retry-After", "1"),),
            )
            return
        except RuntimeError as exc:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
            return

        try:
            self.send_response(HTTPStatus.OK)
            self._security_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.connection.settimeout(max(2.0, self.live_server.hub.heartbeat_interval * 2.0))

            initial = format_sse(
                "status",
                {
                    "state": "connected",
                    "clients": self.live_server.hub.snapshot()["clients"],
                },
                retry_ms=1000,
            )
            self.wfile.write(initial)
            self.wfile.flush()

            while True:
                try:
                    message = subscription.get(
                        timeout=self.live_server.hub.heartbeat_interval
                    )
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    continue
                if message is None:
                    break
                self.wfile.write(message.encoded)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
            pass
        finally:
            subscription.close()
            self.close_connection = True


class LiveWebServer:
    """Lifecycle wrapper around the loopback HTTP/SSE server."""

    def __init__(
        self,
        hub: TelemetryHub,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        web_root: Path = DEFAULT_WEB_ROOT,
    ) -> None:
        if host != DEFAULT_HOST:
            raise ValueError("host must be exactly 127.0.0.1")
        if not 0 <= port <= 65535:
            raise ValueError("port must be between 0 and 65535")
        index_path = Path(web_root).resolve() / "index.html"
        index_html = index_path.read_bytes()
        self.hub = hub
        self._httpd = _LoopbackHTTPServer(
            (host, port),
            _LiveRequestHandler,
            hub=hub,
            index_html=index_html,
        )
        bound_host, bound_port = self._httpd.server_address[:2]
        self.url = f"http://{bound_host}:{bound_port}/"
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._stopped = False
        self._stop_complete = threading.Event()

    def start(self) -> str:
        with self._lifecycle_lock:
            if self._stopped:
                raise RuntimeError("live web server has already stopped")
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._httpd.serve_forever,
                    kwargs={"poll_interval": 0.05},
                    name="imu-live-web",
                    daemon=True,
                )
                self._thread.start()
            thread = self._thread
        if not self._httpd.ready.wait(timeout=2.0) or not thread.is_alive():
            self.stop()
            raise RuntimeError("live web server failed to start")
        return self.url

    def stop(self) -> None:
        stop_owner = False
        with self._lifecycle_lock:
            if not self._stopped:
                self._stopped = True
                stop_owner = True
            thread = self._thread
        if not stop_owner:
            self._stop_complete.wait(timeout=3.0)
            return
        self._httpd.shutdown_requested.set()
        try:
            self.hub.close()
            if thread is not None:
                self._httpd.shutdown()
            self._httpd.server_close()
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2.0)
        finally:
            self._stop_complete.set()

    def shutdown_requested(self) -> bool:
        """Return whether the dashboard requested a graceful process stop."""
        return self._httpd.shutdown_requested.is_set()

    def __enter__(self) -> "LiveWebServer":
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve the local IMU dashboard")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--web-root", type=Path, default=DEFAULT_WEB_ROOT)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    hub = TelemetryHub()
    server = LiveWebServer(hub, args.host, args.port, args.web_root)
    url = server.start()
    hub.publish("status", {"state": "waiting", "message": "telemetry not connected"})
    print(f"Live dashboard: {url}", flush=True)
    try:
        while not server.shutdown_requested():
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
