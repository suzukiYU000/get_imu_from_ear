from __future__ import annotations

import unittest

from capture_imu import CaptureInfo
from imu_live import (
    _capture_envelope,
    _idle_timed_out,
    _parser,
    _reconnect_delay,
    _validate_args,
    csv_row_to_telemetry,
)


class ReplayConversionTests(unittest.TestCase):
    def test_reconstructs_nullable_v2_telemetry(self) -> None:
        row = {
            "protocol_version": "2",
            "device": "WF-1000XM6",
            "rotation_x_rad": "0.1",
            "rotation_y_rad": "-0.2",
            "rotation_z_rad": "0.3",
            "quaternion_w": "1",
            "quaternion_x": "0",
            "quaternion_y": "0",
            "quaternion_z": "0",
            "yaw_deg": "10",
            "pitch_deg": "20",
            "roll_deg": "30",
            "gyro_x_rad_s": "0",
            "gyro_y_rad_s": "0",
            "gyro_z_rad_s": "0",
            "accel_x_m_s2": "",
            "accel_y_m_s2": "",
            "accel_z_m_s2": "",
            "reset_counter": "2",
            "packets_per_second": "25",
            "receive_latency_ms": "-1",
        }
        sample = csv_row_to_telemetry(row)
        self.assertEqual(sample["version"], 2)
        self.assertEqual(sample["rotationVector"], [0.1, -0.2, 0.3])
        self.assertEqual(sample["gyroscope"], [0.0, 0.0, 0.0])
        self.assertFalse(sample["gyroscopeAvailable"])
        self.assertIsNone(sample["accelerometer"])
        self.assertFalse(sample["accelerometerAvailable"])

    def test_capture_envelope_retains_legacy_bridge_key(self) -> None:
        capture = CaptureInfo(
            received_at="2026-07-14T14:00:00+09:00",
            received_monotonic_ns=123,
            interarrival_ms=40.0,
            receiver_sequence=7,
            bridge_version="python-hidapi/1.0.0",
            axis_map="XYZ",
            invert_axes="none",
            smoothing=1.0,
        )
        envelope = _capture_envelope({"version": 2}, capture)
        self.assertEqual(envelope["capture"]["sourceVersion"], "python-hidapi/1.0.0")
        self.assertEqual(envelope["capture"]["bridgeVersion"], "python-hidapi/1.0.0")
        self.assertEqual(envelope["capture"]["receiverSequence"], 7)


class ArgumentTests(unittest.TestCase):
    def test_defaults_to_direct_hid_and_current_dashboard_port(self) -> None:
        args = _parser().parse_args(["--no-record", "--no-browser"])
        _validate_args(args)
        self.assertIsNone(args.replay)
        self.assertEqual(args.http_port, 8876)
        self.assertEqual(args.vendor_id, 0x054C)
        self.assertEqual(args.product_id, 0x0F86)
        self.assertEqual(args.idle_reconnect_seconds, 3.0)
        self.assertFalse(args.exit_after_replay)

    def test_idle_timeout_can_be_disabled(self) -> None:
        self.assertTrue(_idle_timed_out(10.0, 13.0, 3.0))
        self.assertFalse(_idle_timed_out(10.0, 99.0, 0.0))

    def test_reconnect_delay_is_exponential_bounded_and_never_hot(self) -> None:
        self.assertEqual(_reconnect_delay(1.0, 15.0, 1), 1.0)
        self.assertEqual(_reconnect_delay(1.0, 15.0, 4), 8.0)
        self.assertEqual(_reconnect_delay(1.0, 15.0, 9), 15.0)
        self.assertEqual(_reconnect_delay(0.0, 15.0, 1), 0.1)

    def test_rejects_duplicate_or_unknown_inverted_axes(self) -> None:
        for value in ("XX", "Q"):
            with self.subTest(value=value):
                args = _parser().parse_args(["--invert", value])
                with self.assertRaises(ValueError):
                    _validate_args(args)


if __name__ == "__main__":
    unittest.main()
