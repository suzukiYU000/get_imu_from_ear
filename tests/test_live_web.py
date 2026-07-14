from __future__ import annotations

import http.client
import json
import math
import sys
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from live_web import (  # noqa: E402
    ClientLimitError,
    LiveWebServer,
    TelemetryHub,
    format_sse,
)


def read_sse_event(response: http.client.HTTPResponse) -> list[str]:
    lines: list[str] = []
    while True:
        raw = response.fp.readline()  # type: ignore[union-attr]
        if not raw:
            raise AssertionError("SSE connection closed before an event completed")
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            return lines
        lines.append(line)


class FormatTests(unittest.TestCase):
    def test_formats_utf8_json_event(self) -> None:
        encoded = format_sse(
            "sample",
            {"device": "イヤホン", "message": "one\ntwo"},
            7,
            retry_ms=1000,
        )
        text = encoded.decode("utf-8")
        self.assertTrue(text.endswith("\n\n"))
        self.assertIn("retry: 1000\n", text)
        self.assertIn("id: 7\n", text)
        self.assertIn("event: sample\n", text)
        self.assertIn('data: {"device":"イヤホン","message":"one\\ntwo"}\n', text)

    def test_rejects_unsafe_event_or_nonfinite_json(self) -> None:
        with self.assertRaises(ValueError):
            format_sse("sample\ndata", {})
        with self.assertRaises(ValueError):
            format_sse("sample", {"bad": math.nan})


class HubTests(unittest.TestCase):
    def test_bounded_mailbox_keeps_newest_without_blocking_publish(self) -> None:
        hub = TelemetryHub(queue_size=2, max_clients=1)
        subscription = hub.subscribe()

        started = time.perf_counter()
        for value in range(1000):
            hub.publish("sample", {"value": value})
        elapsed = time.perf_counter() - started

        first = subscription.get(timeout=0.1)
        second = subscription.get(timeout=0.1)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual([first.payload["value"], second.payload["value"]], [998, 999])  # type: ignore[union-attr]
        self.assertEqual(subscription.dropped, 998)
        self.assertLess(elapsed, 1.0)
        hub.close()
        self.assertIsNone(subscription.get(timeout=0.1))

    def test_enforces_client_limit_and_releases_slot(self) -> None:
        hub = TelemetryHub(max_clients=1)
        first = hub.subscribe()
        with self.assertRaises(ClientLimitError):
            hub.subscribe()
        first.close()
        second = hub.subscribe()
        self.assertEqual(hub.snapshot()["clients"], 1)
        second.close()
        hub.close()

    def test_late_subscriber_receives_latest_sample(self) -> None:
        hub = TelemetryHub()
        hub.publish("status", {"state": "waiting"})
        latest = hub.publish("sample", {"sequence": 22}, event_id=22)
        subscription = hub.subscribe()
        received = subscription.get(timeout=0.1)
        self.assertEqual(received, latest)
        subscription.close()
        hub.close()


class HttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.hub = TelemetryHub(heartbeat_interval=0.05)
        self.server = LiveWebServer(self.hub, port=0, web_root=ROOT / "web")
        self.url = self.server.start()
        parsed = urlsplit(self.url)
        self.host = parsed.hostname or ""
        self.port = parsed.port or 0

    def tearDown(self) -> None:
        self.server.stop()

    def request(
        self,
        path: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[http.client.HTTPResponse, bytes]:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=2)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response, body

    def assert_security_headers(self, response: http.client.HTTPResponse) -> None:
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
        self.assertIn("default-src 'none'", response.getheader("Content-Security-Policy") or "")
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))

    def test_serves_dashboard_and_health_with_security_headers(self) -> None:
        response, body = self.request("/")
        self.assertEqual(response.status, 200)
        self.assertIn("text/html", response.getheader("Content-Type") or "")
        self.assertIn("EventSource", body.decode("utf-8"))
        self.assertIn("orientation-canvas", body.decode("utf-8"))
        self.assertIn('id="set-pose-reference"', body.decode("utf-8"))
        self.assertIn("現在の姿勢を初期姿勢に設定", body.decode("utf-8"))
        self.assertIn('id="stop-process"', body.decode("utf-8"))
        self.assertIn("初期軸 右:X / 上:Z / 奥:Y", body.decode("utf-8"))
        self.assertIn("return [vector[0], vector[2], vector[1]]", body.decode("utf-8"))
        for face_color in (
            "--face-x-near",
            "--face-x-far",
            "--face-y-negative",
            "--face-y-positive",
            "--face-z-negative",
            "--face-z-positive",
        ):
            self.assertIn(face_color, body.decode("utf-8"))
        self.assert_security_headers(response)

        response, body = self.request("/health")
        self.assertEqual(response.status, 200)
        health = json.loads(body)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["maxClients"], 4)
        self.assertIsNone(health["lastSampleAgeMs"])
        self.assert_security_headers(response)

    def test_unknown_path_is_404_and_does_not_enable_cors(self) -> None:
        response, body = self.request("/../../secret")
        self.assertEqual(response.status, 404)
        self.assertEqual(json.loads(body), {"error": "not found"})
        self.assert_security_headers(response)

    def test_rejects_untrusted_host_header(self) -> None:
        response, body = self.request("/health", headers={"Host": "example.invalid"})
        self.assertEqual(response.status, 421)
        self.assertEqual(json.loads(body), {"error": "loopback only"})
        self.assert_security_headers(response)

    def test_shutdown_requires_same_origin_confirmation_and_sets_event(self) -> None:
        response, body = self.request("/shutdown", method="POST")
        self.assertEqual(response.status, 403)
        self.assertEqual(json.loads(body), {"error": "confirmation required"})
        self.assertFalse(self.server.shutdown_requested())
        self.assert_security_headers(response)

        response, body = self.request(
            "/shutdown",
            method="POST",
            headers={
                "X-IMU-Shutdown": "confirm",
                "Origin": "https://example.invalid",
            },
        )
        self.assertEqual(response.status, 403)
        self.assertEqual(json.loads(body), {"error": "same origin required"})
        self.assertFalse(self.server.shutdown_requested())

        valid_headers = {
            "X-IMU-Shutdown": "confirm",
            "Origin": self.url.rstrip("/"),
            "Sec-Fetch-Site": "same-origin",
        }
        response, body = self.request(
            "/shutdown",
            method="POST",
            headers=valid_headers,
            body=b"{}",
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(json.loads(body), {"error": "request body not allowed"})
        self.assertFalse(self.server.shutdown_requested())

        published_before = self.hub.snapshot()["publishedEvents"]
        response, body = self.request(
            "/shutdown",
            method="POST",
            headers=valid_headers,
        )
        self.assertEqual(response.status, 202)
        self.assertEqual(json.loads(body), {"status": "stopping"})
        self.assertTrue(self.server.shutdown_requested())
        self.assertEqual(response.getheader("Connection"), "close")
        self.assertEqual(self.hub.snapshot()["publishedEvents"], published_before + 1)
        self.assert_security_headers(response)

        response, body = self.request(
            "/shutdown",
            method="POST",
            headers=valid_headers,
        )
        self.assertEqual(response.status, 202)
        self.assertEqual(json.loads(body), {"status": "stopping"})
        self.assertEqual(self.hub.snapshot()["publishedEvents"], published_before + 1)

    def test_sse_initial_status_sample_and_heartbeat(self) -> None:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=2)
        connection.request("GET", "/events")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/event-stream; charset=utf-8")
        self.assert_security_headers(response)

        initial = read_sse_event(response)
        self.assertIn("event: status", initial)
        self.assertTrue(any(line.startswith("data: ") for line in initial))

        self.hub.publish(
            "sample",
            {
                "capture": {"interarrivalMs": 40.0, "receiverSequence": 9},
                "telemetry": {"quaternion": [1.0, 0.0, 0.0, 0.0]},
            },
            event_id=9,
        )
        sample = read_sse_event(response)
        self.assertIn("id: 9", sample)
        self.assertIn("event: sample", sample)
        data_line = next(line for line in sample if line.startswith("data: "))
        self.assertEqual(json.loads(data_line[6:])["capture"]["receiverSequence"], 9)

        heartbeat = read_sse_event(response)
        self.assertEqual(heartbeat, [": heartbeat"])
        connection.close()

    def test_stop_is_clean_and_idempotent(self) -> None:
        self.server.stop()
        self.server.stop()
        self.assertEqual(self.hub.snapshot()["status"], "closed")

    def test_non_loopback_bind_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            LiveWebServer(TelemetryHub(), host="0.0.0.0", port=0, web_root=ROOT / "web")


if __name__ == "__main__":
    unittest.main()
