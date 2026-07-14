#!/usr/bin/env python3
"""Receive Sony Head Tracker JSON telemetry and optionally record it.

The bridge sends one UTF-8 JSON datagram per HID sample to 127.0.0.1:4243.
This listener has no third-party Python dependencies.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import socket
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO


CSV_FIELDS = (
    "received_at",
    "received_monotonic_ns",
    "interarrival_ms",
    "receiver_sequence",
    "protocol_version",
    "bridge_version",
    "axis_map",
    "invert_axes",
    "smoothing",
    "device",
    "rotation_x_rad",
    "rotation_y_rad",
    "rotation_z_rad",
    "quaternion_w",
    "quaternion_x",
    "quaternion_y",
    "quaternion_z",
    "yaw_deg",
    "pitch_deg",
    "roll_deg",
    "gyro_x_rad_s",
    "gyro_y_rad_s",
    "gyro_z_rad_s",
    "accel_x_m_s2",
    "accel_y_m_s2",
    "accel_z_m_s2",
    "reset_counter",
    "packets_per_second",
    "receive_latency_ms",
)

SUPPORTED_PROTOCOL_VERSION = 2


@dataclass(frozen=True)
class CaptureInfo:
    received_at: str
    received_monotonic_ns: int
    interarrival_ms: float | None
    receiver_sequence: int
    bridge_version: str
    axis_map: str
    invert_axes: str
    smoothing: float


def _vector(value: Any, size: int) -> list[float] | None:
    if not isinstance(value, list) or len(value) != size:
        return None
    vector: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        number = float(item)
        if not math.isfinite(number):
            return None
        vector.append(number)
    return vector


def _validate_optional_vector(value: dict[str, Any], key: str, size: int) -> None:
    field = value.get(key)
    if field is not None and _vector(field, size) is None:
        raise ValueError(f"{key} must be null or a finite {size}-element array")


def _validate_optional_number(value: dict[str, Any], key: str) -> None:
    field = value.get(key)
    if field is None:
        return
    if isinstance(field, bool) or not isinstance(field, (int, float)):
        raise ValueError(f"{key} must be a finite number")
    if not math.isfinite(float(field)):
        raise ValueError(f"{key} must be a finite number")


def decode_datagram(payload: bytes) -> dict[str, Any]:
    """Decode and minimally validate one bridge JSON datagram."""
    value = json.loads(payload.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("telemetry JSON must be an object")
    if value.get("version") != SUPPORTED_PROTOCOL_VERSION:
        raise ValueError(
            f"unsupported telemetry version {value.get('version')!r}; "
            f"expected {SUPPORTED_PROTOCOL_VERSION}"
        )
    if _vector(value.get("rotationVector"), 3) is None:
        raise ValueError("rotationVector must be a finite three-element array")
    _validate_optional_vector(value, "quaternion", 4)
    _validate_optional_vector(value, "yprDegrees", 3)
    _validate_optional_vector(value, "gyroscope", 3)
    _validate_optional_vector(value, "accelerometer", 3)
    for key in ("packetsPerSecond", "receiveLatencyMs"):
        _validate_optional_number(value, key)
    if value.get("device") is not None and not isinstance(value.get("device"), str):
        raise ValueError("device must be a string or null")
    reset_counter = value.get("resetCounter")
    if reset_counter is not None and (
        isinstance(reset_counter, bool) or not isinstance(reset_counter, int)
    ):
        raise ValueError("resetCounter must be an integer or null")
    return value


def flatten_sample(
    sample: dict[str, Any], capture: CaptureInfo
) -> dict[str, Any]:
    """Convert one bridge sample to a stable, flat CSV row."""
    rotation = _vector(sample.get("rotationVector"), 3)
    quaternion = _vector(sample.get("quaternion"), 4)
    ypr = _vector(sample.get("yprDegrees"), 3)
    gyro = _vector(sample.get("gyroscope"), 3)
    acceleration = _vector(sample.get("accelerometer"), 3)

    row: dict[str, Any] = {field: "" for field in CSV_FIELDS}
    row.update(
        {
            "received_at": capture.received_at,
            "received_monotonic_ns": capture.received_monotonic_ns,
            "interarrival_ms": (
                "" if capture.interarrival_ms is None else capture.interarrival_ms
            ),
            "receiver_sequence": capture.receiver_sequence,
            "protocol_version": sample.get("version", ""),
            "bridge_version": capture.bridge_version,
            "axis_map": capture.axis_map,
            "invert_axes": capture.invert_axes,
            "smoothing": capture.smoothing,
            "device": sample.get("device") or "",
            "reset_counter": sample.get("resetCounter", ""),
            "packets_per_second": sample.get("packetsPerSecond", ""),
            "receive_latency_ms": sample.get("receiveLatencyMs", ""),
        }
    )
    if rotation:
        row.update(zip(CSV_FIELDS[10:13], rotation, strict=True))
    if quaternion:
        row.update(zip(CSV_FIELDS[13:17], quaternion, strict=True))
    if ypr:
        row.update(zip(CSV_FIELDS[17:20], ypr, strict=True))
    if gyro:
        row.update(zip(CSV_FIELDS[20:23], gyro, strict=True))
    if acceleration:
        row.update(zip(CSV_FIELDS[23:26], acceleration, strict=True))
    return row


def _format_vector(value: Any, precision: int = 4) -> str:
    vector = _vector(value, 3)
    if vector is None:
        return "unavailable"
    return "(" + ", ".join(f"{item:+.{precision}f}" for item in vector) + ")"


def _quaternion_distance(first: Any, current: Any) -> float | None:
    left = _vector(first, 4)
    right = _vector(current, 4)
    if left is None or right is None:
        return None
    left_norm = math.sqrt(sum(item * item for item in left))
    right_norm = math.sqrt(sum(item * item for item in right))
    if left_norm == 0 or right_norm == 0:
        return None
    dot = abs(sum(a * b for a, b in zip(left, right, strict=True)))
    dot = min(1.0, dot / (left_norm * right_norm))
    return 2.0 * math.acos(dot)


class Recorder:
    def __init__(self, path: Path | None, *, fsync_interval: float = 1.0) -> None:
        if fsync_interval < 0:
            raise ValueError("fsync_interval cannot be negative")
        self.path = path
        self.fsync_interval = fsync_interval
        self.stream: TextIO | None = None
        self.csv_writer: csv.DictWriter[str] | None = None
        self.records_written = 0
        self._last_fsync = 0.0

    def _flush(self, *, force_fsync: bool = False) -> None:
        if self.stream is None:
            return
        self.stream.flush()
        now = time.monotonic()
        if force_fsync or not self.fsync_interval or (
            now - self._last_fsync >= self.fsync_interval
        ):
            os.fsync(self.stream.fileno())
            self._last_fsync = now

    def __enter__(self) -> "Recorder":
        if self.path is None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Never silently destroy an earlier capture if a name is reused.
        self.stream = self.path.open("x", encoding="utf-8", newline="")
        if self.path.suffix.lower() == ".csv":
            self.csv_writer = csv.DictWriter(self.stream, fieldnames=CSV_FIELDS)
            self.csv_writer.writeheader()
            self._flush(force_fsync=True)
        return self

    def write(
        self, sample: dict[str, Any], capture: CaptureInfo
    ) -> None:
        if self.stream is None:
            return
        if self.csv_writer is not None:
            self.csv_writer.writerow(flatten_sample(sample, capture))
        else:
            envelope = {
                "capture": {
                    "receivedAt": capture.received_at,
                    "receivedMonotonicNs": capture.received_monotonic_ns,
                    "interarrivalMs": capture.interarrival_ms,
                    "receiverSequence": capture.receiver_sequence,
                    "bridgeVersion": capture.bridge_version,
                    "axisMap": capture.axis_map,
                    "invertAxes": capture.invert_axes,
                    "smoothing": capture.smoothing,
                },
                "telemetry": sample,
            }
            self.stream.write(json.dumps(envelope, ensure_ascii=False) + "\n")
        self.records_written += 1
        self._flush()

    def __exit__(self, *_: object) -> None:
        if self.stream is not None:
            try:
                self._flush(force_fsync=True)
            finally:
                self.stream.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Receive WF-1000XM6 motion telemetry from Sony Head Tracker. "
            "CSV is selected when --output ends in .csv; other suffixes use JSONL."
        )
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4243)
    parser.add_argument(
        "--output",
        type=Path,
        help="record each valid datagram received by this process to CSV or JSONL",
    )
    parser.add_argument(
        "--stdout",
        choices=("pretty", "jsonl", "none"),
        default="pretty",
        help="terminal output format (default: pretty)",
    )
    parser.add_argument(
        "--display-hz",
        type=float,
        default=5.0,
        help="maximum pretty-print refresh rate; 0 prints every sample",
    )
    parser.add_argument(
        "--seconds", type=float, default=0.0, help="stop after this many seconds"
    )
    parser.add_argument(
        "--count", type=int, default=0, help="stop after this many valid samples"
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=0.0,
        help="fail after this many seconds without telemetry (default: wait forever)",
    )
    parser.add_argument("--bridge-version", default="2.2.0")
    parser.add_argument(
        "--axis-map",
        choices=("XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX"),
        default="XYZ",
        help="axis mapping used by the bridge",
    )
    parser.add_argument(
        "--invert",
        default="none",
        help="axes inverted by the bridge (for example XZ, or none)",
    )
    parser.add_argument(
        "--smoothing",
        type=float,
        default=1.0,
        help="orientation smoothing used by the bridge (0.01 through 1.0)",
    )
    return parser


def receive(args: argparse.Namespace) -> int:
    if not 1 <= args.port <= 65535:
        raise ValueError("--port must be between 1 and 65535")
    if args.host != "127.0.0.1":
        raise ValueError("--host is restricted to 127.0.0.1 for local-only telemetry")
    if (
        args.display_hz < 0
        or args.seconds < 0
        or args.count < 0
        or args.idle_timeout < 0
    ):
        raise ValueError("rate, duration, and count values cannot be negative")
    if not 0.01 <= args.smoothing <= 1.0:
        raise ValueError("--smoothing must be between 0.01 and 1.0")
    invert_axes = args.invert.upper()
    if invert_axes == "NONE":
        invert_axes = "none"
    elif (
        not invert_axes
        or any(axis not in "XYZ" for axis in invert_axes)
        or len(set(invert_axes)) != len(invert_axes)
    ):
        raise ValueError("--invert must be none or a unique combination of X, Y, Z")

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((args.host, args.port))
    sock.settimeout(0.5)

    destination = f"; recording valid datagrams to {args.output}" if args.output else ""
    print(
        f"Listening on udp://{args.host}:{args.port}{destination}. Ctrl-C to stop.",
        file=sys.stderr,
        flush=True,
    )

    started = time.monotonic()
    last_valid_packet = started
    last_valid_monotonic_ns: int | None = None
    last_display = 0.0
    sequence = 0
    malformed = 0
    warned_no_acceleration = False
    warned_no_gyroscope = False
    warned_zero_gyroscope = False
    reference_quaternion: Any = None
    max_orientation_change = 0.0
    max_gyro_norm = 0.0
    exit_code = 0

    try:
        with Recorder(args.output) as recorder:
            while True:
                now = time.monotonic()
                if args.seconds and now - started >= args.seconds:
                    break
                if args.count and sequence >= args.count:
                    break
                if args.idle_timeout and now - last_valid_packet >= args.idle_timeout:
                    print(
                        f"No telemetry received for {args.idle_timeout:g} seconds. "
                        "Check that the bridge window is still tracking.",
                        file=sys.stderr,
                    )
                    exit_code = 2
                    break

                try:
                    payload, _ = sock.recvfrom(65535)
                except TimeoutError:
                    continue

                received_monotonic_ns = time.monotonic_ns()
                try:
                    sample = decode_datagram(payload)
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    malformed += 1
                    print(f"Ignored malformed datagram: {exc}", file=sys.stderr)
                    continue

                received_monotonic = received_monotonic_ns / 1_000_000_000
                last_valid_packet = received_monotonic
                interarrival_ms = (
                    None
                    if last_valid_monotonic_ns is None
                    else (received_monotonic_ns - last_valid_monotonic_ns) / 1_000_000
                )
                last_valid_monotonic_ns = received_monotonic_ns
                sequence += 1
                received_at = datetime.now(timezone.utc).astimezone().isoformat(
                    timespec="milliseconds"
                )
                capture = CaptureInfo(
                    received_at=received_at,
                    received_monotonic_ns=received_monotonic_ns,
                    interarrival_ms=interarrival_ms,
                    receiver_sequence=sequence,
                    bridge_version=args.bridge_version,
                    axis_map=args.axis_map,
                    invert_axes=invert_axes,
                    smoothing=args.smoothing,
                )
                recorder.write(sample, capture)

                if sample.get("accelerometer") is None and not warned_no_acceleration:
                    print(
                        "accelerometer=null: this firmware/HID descriptor does not "
                        "publish raw linear acceleration.",
                        file=sys.stderr,
                    )
                    warned_no_acceleration = True

                gyro = _vector(sample.get("gyroscope"), 3)
                if gyro is None and not warned_no_gyroscope:
                    print("gyroscope=null: angular velocity is unavailable.", file=sys.stderr)
                    warned_no_gyroscope = True
                elif gyro is not None:
                    max_gyro_norm = max(
                        max_gyro_norm, math.sqrt(sum(item * item for item in gyro))
                    )

                if reference_quaternion is None:
                    reference_quaternion = sample.get("quaternion")
                else:
                    change = _quaternion_distance(
                        reference_quaternion, sample.get("quaternion")
                    )
                    if change is not None:
                        max_orientation_change = max(max_orientation_change, change)
                if (
                    not warned_zero_gyroscope
                    and sequence >= 50
                    and max_orientation_change >= 0.2
                    and max_gyro_norm <= 1e-9
                ):
                    print(
                        "WARNING: orientation changed by at least 0.2 rad while all "
                        "gyroscope samples stayed zero. Treat XM6 angular velocity as "
                        "zero-filled/unavailable for this session.",
                        file=sys.stderr,
                    )
                    warned_zero_gyroscope = True

                should_display = args.stdout != "none"
                if args.stdout == "pretty" and args.display_hz:
                    should_display = (
                        received_monotonic - last_display >= 1.0 / args.display_hz
                    )
                if not should_display:
                    continue
                last_display = received_monotonic

                if args.stdout == "jsonl":
                    print(json.dumps(sample, ensure_ascii=False), flush=True)
                else:
                    print(
                        f"#{sequence:07d} "
                        f"ypr_deg={_format_vector(sample.get('yprDegrees'), 2)} "
                        f"gyro_rad_s={_format_vector(sample.get('gyroscope'))} "
                        f"accel_m_s2={_format_vector(sample.get('accelerometer'))} "
                        f"pps={sample.get('packetsPerSecond', '?')}",
                        flush=True,
                    )
    except KeyboardInterrupt:
        print("\nStopped by user.", file=sys.stderr)
    finally:
        sock.close()

    print(
        f"Received {sequence} valid sample(s); ignored {malformed} malformed datagram(s).",
        file=sys.stderr,
    )
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        return receive(args)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
