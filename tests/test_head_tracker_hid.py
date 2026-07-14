from __future__ import annotations

import hashlib
import math
import struct
import unittest
from unittest import mock

import head_tracker_hid as tracker


# Exact SDP HID report descriptor printed by bluetooth-probe for this physical
# WF-1000XM6.  Keeping the fixture independent from the production constant
# detects accidental edits to the fallback profile.
XM6_DESCRIPTOR = bytes.fromhex(
    """
    05 20 09 E1 A1 01 85 02 0A 08 03 15 00 25 7F 75 08 95 17 B1 03
    0A 02 03 15 80 25 7F 75 08 95 10 B1 03 85 01 0A 16 03 15 00
    25 01 75 01 95 01 A1 02 0A 40 08 0A 41 08 B1 00 C0 0A 19 03
    15 00 25 01 75 01 95 01 A1 02 0A 55 08 0A 51 08 B1 00 C0
    0A 0E 03 15 00 25 3F 35 28 45 29 75 06 95 01 66 01 10 55
    0D B1 02 0A 44 05 16 01 80 26 FF 7F 37 60 4F 46 ED 47 A1
    B0 B9 12 55 08 75 10 95 03 81 02 0A 45 05 16 01 80 26 FF
    7F 35 E0 45 20 55 00 75 10 95 03 81 02 0A 46 05 15 00 25
    7F 35 00 45 00 55 00 75 08 95 01 81 02 C0
    """
)
XM6_HASH = "cbac207994e0070fdd2aa1e6bb654d3b31f10f3a0c671c86ee0106a4e2169f65"
MOTION_PACKET = bytes.fromhex("01 CB FC 1F FD EA F9 00 00 00 00 00 00 02")


def description_report() -> bytes:
    marker = b"#AndroidHeadTracker#1.0"
    assert len(marker) == 23
    return bytes([2]) + marker + bytes(16)


class DescriptorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.descriptor = tracker.parse_report_descriptor(XM6_DESCRIPTOR)

    def test_exact_hardware_fixture_identity(self) -> None:
        self.assertEqual(len(XM6_DESCRIPTOR), 170)
        self.assertEqual(hashlib.sha256(XM6_DESCRIPTOR).hexdigest(), XM6_HASH)
        self.assertEqual(tracker.WF_1000XM6_REPORT_DESCRIPTOR, XM6_DESCRIPTOR)
        self.assertEqual(tracker.WF_1000XM6_DESCRIPTOR_SHA256, XM6_HASH)

    def test_parses_collections_fields_and_report_lengths(self) -> None:
        self.assertTrue(
            self.descriptor.has_top_level_usage(
                tracker.SENSOR_PAGE, tracker.OTHER_CUSTOM
            )
        )
        self.assertEqual(self.descriptor.report_ids("feature"), (1, 2))
        self.assertEqual(self.descriptor.max_report_length("feature"), 40)
        self.assertEqual(self.descriptor.report_length("feature", 1), 2)
        self.assertEqual(self.descriptor.max_report_length("input"), 14)

        rotation = self.descriptor.require(
            "input", tracker.SENSOR_PAGE, tracker.ROTATION_VECTOR
        )
        gyro = self.descriptor.require(
            "input", tracker.SENSOR_PAGE, tracker.ANGULAR_VELOCITY
        )
        reset = self.descriptor.require(
            "input", tracker.SENSOR_PAGE, tracker.RESET_COUNTER
        )
        self.assertEqual(
            (rotation.report_id, rotation.bit_offset, rotation.bit_size, rotation.count),
            (1, 0, 16, 3),
        )
        self.assertEqual((gyro.bit_offset, gyro.bit_size, gyro.count), (48, 16, 3))
        self.assertEqual((reset.bit_offset, reset.bit_size, reset.count), (96, 8, 1))
        self.assertIsNone(
            self.descriptor.find(
                "input", tracker.SENSOR_PAGE, tracker.ACCELERATION_VECTOR
            )
        )

    def test_parses_non_byte_aligned_feature_selectors(self) -> None:
        reporting = self.descriptor.require(
            "feature", tracker.SENSOR_PAGE, tracker.REPORTING_STATE
        )
        power = self.descriptor.require(
            "feature", tracker.SENSOR_PAGE, tracker.POWER_STATE
        )
        interval = self.descriptor.require(
            "feature", tracker.SENSOR_PAGE, tracker.REPORT_INTERVAL
        )
        self.assertEqual(reporting.bit_offset, 0)
        self.assertEqual(reporting.selectors, (0x0840, 0x0841))
        self.assertEqual(power.bit_offset, 1)
        self.assertEqual(power.selectors, (0x0855, 0x0851))
        self.assertEqual(interval.bit_offset, 2)
        self.assertEqual(interval.bit_size, 6)
        self.assertEqual(interval.unit_exponent, -3)
        self.assertAlmostEqual(interval.scale(0), 0.040)
        self.assertAlmostEqual(interval.scale(63), 0.041)

    def test_decodes_recorded_motion_packet(self) -> None:
        decoded = self.descriptor.decode_report("input", MOTION_PACKET)
        rotation = decoded[(tracker.SENSOR_PAGE, tracker.ROTATION_VECTOR)]
        gyro = decoded[(tracker.SENSOR_PAGE, tracker.ANGULAR_VELOCITY)]
        reset = decoded[(tracker.SENSOR_PAGE, tracker.RESET_COUNTER)]
        rotation_field = self.descriptor.require(
            "input", tracker.SENSOR_PAGE, tracker.ROTATION_VECTOR
        )
        self.assertEqual(rotation_field.raw_values(MOTION_PACKET), [-821, -737, -1558])
        self.assertEqual(gyro, [0.0, 0.0, 0.0])
        self.assertEqual(reset, [2.0])
        self.assertAlmostEqual(rotation[0], rotation_field.scale(-821), places=12)
        self.assertAlmostEqual(rotation[1], rotation_field.scale(-737), places=12)
        self.assertAlmostEqual(rotation[2], rotation_field.scale(-1558), places=12)

    def test_descriptor_scaling_boundaries(self) -> None:
        report = bytes([1]) + struct.pack(
            "<hhhhhhB", -32767, 0, 32767, -32767, 0, 32767, 127
        )
        decoded = self.descriptor.decode_report("input", report)
        rotation = decoded[(tracker.SENSOR_PAGE, tracker.ROTATION_VECTOR)]
        gyro = decoded[(tracker.SENSOR_PAGE, tracker.ANGULAR_VELOCITY)]
        self.assertAlmostEqual(rotation[0], -3.14159264, places=8)
        self.assertAlmostEqual(rotation[1], 0.0, places=7)
        self.assertAlmostEqual(rotation[2], 3.14159265, places=8)
        self.assertEqual(gyro, [-32.0, 0.0, 32.0])

    def test_rejects_truncated_report_and_descriptor(self) -> None:
        with self.assertRaises(tracker.HidReportError):
            self.descriptor.decode_report("input", MOTION_PACKET[:-1])
        with self.assertRaises(tracker.HidDescriptorError):
            tracker.parse_report_descriptor(XM6_DESCRIPTOR[:-1])


class FeatureReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.descriptor = tracker.parse_report_descriptor(XM6_DESCRIPTOR)

    def test_fastest_configuration_is_golden_01_03_and_preserves_tail(self) -> None:
        current = bytes([1, 0xFF]) + bytes(range(2, 40))
        configured = tracker.configure_android_feature_reports(
            self.descriptor, {1: current}
        )[1]
        self.assertEqual(len(configured), 40)
        self.assertEqual(configured[:2], b"\x01\x03")
        self.assertEqual(configured[2:], current[2:])

    def test_slowest_supported_interval_encodes_raw_63(self) -> None:
        configured = tracker.configure_android_feature_reports(
            self.descriptor, {1: bytes([1]) + bytes(39)}, interval_seconds=0.041
        )[1]
        self.assertEqual(configured[:2], b"\x01\xFF")

    def test_description_feature_field_decodes_marker(self) -> None:
        field = self.descriptor.require(
            "feature", tracker.SENSOR_PAGE, tracker.SENSOR_DESCRIPTION
        )
        text = bytes(field.raw_values(description_report())).decode("ascii")
        self.assertEqual(text, "#AndroidHeadTracker#1.0")


class FakeTransport:
    def __init__(self, *, fail_after_feature_write: bool = False) -> None:
        self.closed = False
        self.opened_path: bytes | str | None = None
        self.features = {
            1: bytes([1]) + bytes(39),
            2: description_report(),
        }
        self.packets = [MOTION_PACKET]
        self.sent_features = []
        self.fail_after_feature_write = fail_after_feature_write

    def list_candidates(self, vendor_id=None, product_id=None):
        candidate = {
            "path": b"fake-path",
            "vendor_id": tracker.SONY_VENDOR_ID,
            "product_id": tracker.WF_1000XM6_PRODUCT_ID,
            "usage_page": tracker.SENSOR_PAGE,
            "usage": tracker.OTHER_CUSTOM,
            "product_string": "WF-1000XM6",
        }
        if vendor_id not in (None, candidate["vendor_id"]):
            return []
        if product_id not in (None, candidate["product_id"]):
            return []
        return [candidate]

    def open_path(self, path):
        self.opened_path = path
        self.closed = False

    def get_report_descriptor(self):
        return XM6_DESCRIPTOR

    def get_feature_report(self, report_id, length):
        value = self.features[report_id]
        return value + bytes(max(0, length - len(value)))

    def send_feature_report(self, report):
        self.sent_features.append(bytes(report))
        self.features[report[0]] = bytes(report)
        if self.fail_after_feature_write:
            raise tracker.HidTransportError("simulated missing HIDP acknowledgement")

    def read(self, length, timeout_ms):
        return self.packets.pop(0) if self.packets else b""

    def close(self):
        self.closed = True


class HighLevelTests(unittest.TestCase):
    def test_constructor_does_not_import_hidapi(self) -> None:
        with mock.patch.object(
            tracker.importlib, "import_module", side_effect=AssertionError("imported")
        ) as importer:
            instance = tracker.HidHeadTracker()
        importer.assert_not_called()
        self.assertIsInstance(instance, tracker.HidHeadTracker)

    def test_fake_hardware_open_read_close_emits_v2(self) -> None:
        fake = FakeTransport()
        with mock.patch.object(tracker, "HidApiTransport", return_value=fake):
            instance = tracker.HidHeadTracker()
            metadata = instance.open()
            sample = instance.read()
            self.assertIsNone(instance.read(timeout_ms=1))
            instance.close()

        self.assertEqual(metadata["description"], "#AndroidHeadTracker#1.0")
        self.assertEqual(metadata["report_descriptor_sha256"], XM6_HASH)
        self.assertEqual(metadata["input_report_bytes"], 14)
        self.assertEqual(fake.sent_features[0][:2], b"\x01\x03")
        self.assertEqual(fake.sent_features[-1][:2], b"\x01\x00")
        self.assertEqual(fake.features[1][:2], b"\x01\x00")
        self.assertTrue(fake.closed)
        assert sample is not None
        self.assertEqual(sample["version"], 2)
        self.assertEqual(sample["device"], "WF-1000XM6")
        self.assertEqual(sample["rotationVector"], [0.0, 0.0, 0.0])
        for actual, expected in zip(sample["quaternion"], [1.0, 0.0, 0.0, 0.0]):
            self.assertAlmostEqual(actual, expected, places=14)
        for angle in sample["yprDegrees"]:
            self.assertAlmostEqual(angle, 0.0, places=12)
        self.assertEqual(sample["gyroscope"], [0.0, 0.0, 0.0])
        self.assertEqual(sample["angularVelocity"], sample["gyroscope"])
        self.assertIsNone(sample["accelerometer"])
        self.assertEqual(sample["resetCounter"], 2)
        self.assertEqual(sample["receiveLatencyMs"], -1.0)
        self.assertTrue(math.isfinite(sample["packetsPerSecond"]))

    def test_transport_filters_usage_without_opening_hardware(self) -> None:
        class FakeHid:
            @staticmethod
            def enumerate(vendor_id, product_id):
                return [
                    {"path": b"tracker", "usage_page": 0x20, "usage": 0xE1},
                    {"path": b"keyboard", "usage_page": 0x01, "usage": 0x06},
                ]

        transport = tracker.HidApiTransport(FakeHid())
        candidates = transport.list_candidates()
        self.assertEqual([item["path"] for item in candidates], [b"tracker"])

    def test_accepts_unacknowledged_feature_write_when_readback_matches(self) -> None:
        fake = FakeTransport(fail_after_feature_write=True)
        with mock.patch.object(tracker, "HidApiTransport", return_value=fake):
            instance = tracker.HidHeadTracker()
            metadata = instance.open()
            sample = instance.read(timeout_ms=1)
            instance.close()

        self.assertFalse(metadata["feature_write_acknowledged"])
        self.assertIsNotNone(sample)
        self.assertEqual(fake.sent_features[0][:2], b"\x01\x03")

    def test_skips_feature_write_when_device_is_already_configured(self) -> None:
        fake = FakeTransport()
        fake.features[1] = bytes([1, 3]) + bytes(38)
        with mock.patch.object(tracker, "HidApiTransport", return_value=fake):
            instance = tracker.HidHeadTracker()
            metadata = instance.open()
            instance.close()

        self.assertTrue(metadata["feature_write_acknowledged"])
        self.assertEqual(fake.sent_features, [])

    def test_orientation_pipeline_survives_transport_reopen(self) -> None:
        fake = FakeTransport()
        with mock.patch.object(tracker, "HidApiTransport", return_value=fake):
            instance = tracker.HidHeadTracker()
            pipeline = instance._pipeline
            instance.open()
            instance.close()
            instance.open()

        self.assertIs(instance._pipeline, pipeline)

    def test_orientation_is_continuous_across_device_frame_restart(self) -> None:
        pipeline = tracker._OrientationPipeline("XYZ", "none", 1.0)
        pipeline.process([0.0, 0.0, 0.0])
        _, before, _ = pipeline.process([0.0, 0.0, 1.0])

        pipeline.resume_after_discontinuity()
        _, after, _ = pipeline.process([0.0, 0.0, 0.0])

        for actual, expected in zip(after, before, strict=True):
            self.assertAlmostEqual(actual, expected, places=12)

    def test_configuration_validation(self) -> None:
        with self.assertRaises(ValueError):
            tracker.HidHeadTracker(axis_map="XXZ")
        with self.assertRaises(ValueError):
            tracker.HidHeadTracker(invert="XX")
        with self.assertRaises(ValueError):
            tracker.HidHeadTracker(smoothing=0.0)


if __name__ == "__main__":
    unittest.main()
