from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from capture_imu import CaptureInfo, Recorder, decode_datagram, flatten_sample  # noqa: E402


SAMPLE = {
    "version": 2,
    "device": "WF-1000XM6",
    "rotationVector": [0.1, -0.2, 0.3],
    "quaternion": [1.0, 0.0, 0.0, 0.0],
    "yprDegrees": [10.0, 20.0, 30.0],
    "gyroscope": [0.01, 0.02, 0.03],
    "accelerometer": None,
    "resetCounter": 2,
    "packetsPerSecond": 25.0,
    "receiveLatencyMs": -1.0,
}

CAPTURE = CaptureInfo(
    received_at="2026-07-14T13:00:00+09:00",
    received_monotonic_ns=123_456_789,
    interarrival_ms=40.0,
    receiver_sequence=7,
    bridge_version="2.2.0",
    axis_map="XYZ",
    invert_axes="none",
    smoothing=1.0,
)


class DecodeTests(unittest.TestCase):
    def test_decodes_bridge_object(self) -> None:
        payload = json.dumps(SAMPLE).encode()
        self.assertEqual(decode_datagram(payload), SAMPLE)

    def test_rejects_missing_rotation_vector(self) -> None:
        with self.assertRaises(ValueError):
            decode_datagram(b'{"version":2}')

    def test_rejects_unknown_protocol_version(self) -> None:
        payload = json.dumps({**SAMPLE, "version": 3}).encode()
        with self.assertRaises(ValueError):
            decode_datagram(payload)

    def test_rejects_nonfinite_vector(self) -> None:
        payload = json.dumps({**SAMPLE, "rotationVector": [0.0, float("nan"), 0.0]}).encode()
        with self.assertRaises(ValueError):
            decode_datagram(payload)


class CsvTests(unittest.TestCase):
    def test_null_acceleration_becomes_empty_columns(self) -> None:
        row = flatten_sample(SAMPLE, CAPTURE)
        self.assertEqual(row["device"], "WF-1000XM6")
        self.assertEqual(row["receiver_sequence"], 7)
        self.assertEqual(row["received_monotonic_ns"], 123_456_789)
        self.assertEqual(row["interarrival_ms"], 40.0)
        self.assertEqual(row["axis_map"], "XYZ")
        self.assertEqual(row["gyro_z_rad_s"], 0.03)
        self.assertEqual(row["accel_x_m_s2"], "")

    def test_acceleration_is_preserved_when_present(self) -> None:
        sample = {**SAMPLE, "accelerometer": [1.0, 2.0, 3.0]}
        row = flatten_sample(sample, CAPTURE)
        self.assertEqual(
            [row["accel_x_m_s2"], row["accel_y_m_s2"], row["accel_z_m_s2"]],
            [1.0, 2.0, 3.0],
        )

    def test_recorder_counts_flushes_and_never_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capture.csv"
            with Recorder(path, fsync_interval=0) as recorder:
                recorder.write(SAMPLE, CAPTURE)
                self.assertEqual(recorder.records_written, 1)

            text = path.read_text(encoding="utf-8")
            self.assertIn("received_at", text)
            self.assertIn("WF-1000XM6", text)
            with self.assertRaises(FileExistsError):
                with Recorder(path):
                    pass


if __name__ == "__main__":
    unittest.main()
