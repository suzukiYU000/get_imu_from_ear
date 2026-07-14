#!/usr/bin/env python3
"""Run direct HID capture, CSV recording, and the local live dashboard.

The default path is intentionally a single native process:

    OS HID stack -> hidapi -> normalized sample -> CSV + local SSE dashboard

The old UDP bridge remains available through ``capture_imu.py`` for backwards
compatibility, but this application does not execute it.
"""

from __future__ import annotations

import argparse
import csv
import math
import signal
import sys
import threading
import time
import webbrowser
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from capture_imu import CaptureInfo, Recorder
from live_web import LiveWebServer, TelemetryHub


ROOT = Path(__file__).resolve().parent
APP_VERSION = "1.1.0"
SOURCE_VERSION = f"python-hidapi/{APP_VERSION}"


class HidStreamStalledError(RuntimeError):
    """No input reports arrived before the configured health deadline."""


def _integer(value: str) -> int:
    try:
        return int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"expected an integer such as 0x054c, got {value!r}"
        ) from exc


def _optional_float(value: str | None) -> float | None:
    if value is None or value.strip() == "":
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _csv_vector(row: dict[str, str], names: tuple[str, ...]) -> list[float] | None:
    values = [_optional_float(row.get(name)) for name in names]
    if any(value is None for value in values):
        return None
    return [float(value) for value in values if value is not None]


def csv_row_to_telemetry(row: dict[str, str]) -> dict[str, Any]:
    """Reconstruct telemetry v2 from one CSV row for portable replay."""
    rotation = _csv_vector(
        row, ("rotation_x_rad", "rotation_y_rad", "rotation_z_rad")
    )
    if rotation is None:
        raise ValueError("CSV row has no complete rotation vector")
    quaternion = _csv_vector(
        row, ("quaternion_w", "quaternion_x", "quaternion_y", "quaternion_z")
    )
    ypr = _csv_vector(row, ("yaw_deg", "pitch_deg", "roll_deg"))
    gyro = _csv_vector(
        row, ("gyro_x_rad_s", "gyro_y_rad_s", "gyro_z_rad_s")
    )
    acceleration = _csv_vector(
        row, ("accel_x_m_s2", "accel_y_m_s2", "accel_z_m_s2")
    )
    reset = row.get("reset_counter", "").strip()
    protocol = row.get("protocol_version", "").strip()
    packets_per_second = _optional_float(row.get("packets_per_second"))
    receive_latency_ms = _optional_float(row.get("receive_latency_ms"))
    return {
        "version": int(protocol) if protocol else 2,
        "device": row.get("device", "").strip() or None,
        "rotationVector": rotation,
        "quaternion": quaternion,
        "yprDegrees": ypr,
        "gyroscope": gyro,
        "accelerometer": acceleration,
        "angularVelocity": gyro,
        "resetCounter": int(reset) if reset else 0,
        "packetsPerSecond": (
            packets_per_second if packets_per_second is not None else 0.0
        ),
        "receiveLatencyMs": (
            receive_latency_ms if receive_latency_ms is not None else -1.0
        ),
        "gyroscopeAvailable": False if gyro == [0.0, 0.0, 0.0] else gyro is not None,
        "accelerometerAvailable": acceleration is not None,
    }


def replay_rows(path: Path) -> Iterator[tuple[dict[str, Any], float | None]]:
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames:
            raise ValueError(f"CSV has no header: {path}")
        for row_number, row in enumerate(reader, start=2):
            try:
                sample = csv_row_to_telemetry(row)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid telemetry at CSV row {row_number}: {exc}") from exc
            yield sample, _optional_float(row.get("interarrival_ms"))


def _capture_info(
    *,
    sequence: int,
    received_ns: int,
    previous_ns: int | None,
    source_version: str,
    axis_map: str,
    invert: str,
    smoothing: float,
) -> CaptureInfo:
    return CaptureInfo(
        received_at=datetime.now(timezone.utc).astimezone().isoformat(
            timespec="milliseconds"
        ),
        received_monotonic_ns=received_ns,
        interarrival_ms=(
            None if previous_ns is None else (received_ns - previous_ns) / 1_000_000
        ),
        receiver_sequence=sequence,
        bridge_version=source_version,
        axis_map=axis_map,
        invert_axes=invert,
        smoothing=smoothing,
    )


def _capture_envelope(sample: dict[str, Any], capture: CaptureInfo) -> dict[str, Any]:
    return {
        "capture": {
            "receivedAt": capture.received_at,
            "receivedMonotonicNs": capture.received_monotonic_ns,
            "interarrivalMs": capture.interarrival_ms,
            "receiverSequence": capture.receiver_sequence,
            "sourceVersion": capture.bridge_version,
            # Retained for consumers of the previous JSONL envelope.
            "bridgeVersion": capture.bridge_version,
            "axisMap": capture.axis_map,
            "invertAxes": capture.invert_axes,
            "smoothing": capture.smoothing,
        },
        "telemetry": sample,
    }


def _default_output() -> Path:
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%S_") + f"{now.microsecond // 1000:03d}Z"
    output_dir = ROOT / "data" / "captures"
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir / f"imu_samples_{stamp}.csv"


def _deadline_reached(started: float, seconds: float) -> bool:
    return bool(seconds and time.monotonic() - started >= seconds)


def _idle_timed_out(last_sample: float, now: float, threshold: float) -> bool:
    return bool(threshold and now - last_sample >= threshold)


def _reconnect_delay(base: float, maximum: float, failures: int) -> float:
    """Return a bounded exponential retry delay without allowing a hot loop."""
    minimum = max(0.1, base)
    exponent = max(0, failures - 1)
    return min(maximum, minimum * (2**min(exponent, 20)))


def _sleep_until_next(
    milliseconds: float | None,
    speed: float,
    started: float,
    seconds: float,
    stop_requested: Callable[[], bool],
) -> None:
    if milliseconds is None or milliseconds <= 0:
        return
    remaining = milliseconds / 1000.0 / speed
    while (
        remaining > 0
        and not _deadline_reached(started, seconds)
        and not stop_requested()
    ):
        step = min(remaining, 0.1)
        time.sleep(step)
        remaining -= step


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read an Android Head Tracker directly through hidapi, record CSV, "
            "and serve a loopback-only live dashboard."
        )
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--replay",
        type=Path,
        help="replay an existing capture instead of opening Bluetooth HID",
    )
    parser.add_argument("--replay-speed", type=float, default=1.0)
    parser.add_argument("--replay-loop", action="store_true")
    parser.add_argument(
        "--exit-after-replay",
        action="store_true",
        help="stop the dashboard when a one-shot replay reaches the end",
    )
    parser.add_argument("--vendor-id", type=_integer, default=0x054C)
    parser.add_argument("--product-id", type=_integer, default=0x0F86)
    parser.add_argument(
        "--axis-map",
        choices=("XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX"),
        default="XYZ",
    )
    parser.add_argument(
        "--invert",
        default="none",
        help="axes to invert, for example XZ (default: none)",
    )
    parser.add_argument(
        "--smoothing", type=float, default=1.0, help="quaternion smoothing 0.01..1"
    )
    parser.add_argument("--reconnect-seconds", type=float, default=1.0)
    parser.add_argument(
        "--reconnect-max-seconds",
        type=float,
        default=15.0,
        help="maximum exponential HID reconnect delay (default: 15)",
    )
    parser.add_argument(
        "--idle-reconnect-seconds",
        type=float,
        default=3.0,
        help="reopen HID after this many seconds without input reports; 0 disables",
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--no-record", action="store_true")
    parser.add_argument("--http-port", type=int, default=8876)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--seconds", type=float, default=0.0)
    parser.add_argument("--count", type=int, default=0)
    return parser


def _validate_args(args: argparse.Namespace) -> None:
    if not 1 <= args.http_port <= 65535:
        raise ValueError("--http-port must be between 1 and 65535")
    if args.replay_speed <= 0:
        raise ValueError("--replay-speed must be greater than zero")
    if (
        args.reconnect_seconds < 0
        or args.reconnect_max_seconds <= 0
        or args.idle_reconnect_seconds < 0
        or args.seconds < 0
        or args.count < 0
    ):
        raise ValueError("time and count values cannot be negative")
    if args.reconnect_max_seconds < max(0.1, args.reconnect_seconds):
        raise ValueError(
            "--reconnect-max-seconds must be at least --reconnect-seconds"
        )
    if not 0.01 <= args.smoothing <= 1.0:
        raise ValueError("--smoothing must be between 0.01 and 1.0")
    invert = args.invert.upper()
    if invert == "NONE":
        args.invert = "none"
    elif (
        not invert
        or any(axis not in "XYZ" for axis in invert)
        or len(set(invert)) != len(invert)
    ):
        raise ValueError("--invert must be none or a unique combination of X, Y, Z")
    else:
        args.invert = invert
    if args.no_record and args.output:
        raise ValueError("--output and --no-record cannot be used together")
    if args.replay and not args.replay.is_file():
        raise ValueError(f"replay CSV does not exist: {args.replay}")


def _publish_status(hub: TelemetryHub, state: str, message: str, **extra: Any) -> None:
    payload = {"state": state, "message": message, **extra}
    hub.publish("status", payload)


def _run_replay(
    args: argparse.Namespace,
    hub: TelemetryHub,
    recorder: Recorder,
    started: float,
    stop_requested: Callable[[], bool],
) -> tuple[int, int | None]:
    sequence = 0
    previous_ns: int | None = None
    _publish_status(hub, "replay", f"リプレイ中: {args.replay.name}")
    while not stop_requested():
        for sample, recorded_gap_ms in replay_rows(args.replay):
            if stop_requested() or _deadline_reached(started, args.seconds) or (
                args.count and sequence >= args.count
            ):
                return sequence, previous_ns
            _sleep_until_next(
                recorded_gap_ms,
                args.replay_speed,
                started,
                args.seconds,
                stop_requested,
            )
            if stop_requested():
                return sequence, previous_ns
            received_ns = time.monotonic_ns()
            sequence += 1
            capture = _capture_info(
                sequence=sequence,
                received_ns=received_ns,
                previous_ns=previous_ns,
                source_version="csv-replay/1.0.0",
                axis_map=args.axis_map,
                invert=args.invert,
                smoothing=args.smoothing,
            )
            if recorded_gap_ms is not None:
                capture = replace(capture, interarrival_ms=recorded_gap_ms)
            previous_ns = received_ns
            recorder.write(sample, capture)
            hub.publish("sample", _capture_envelope(sample, capture))
        if not args.replay_loop:
            return sequence, previous_ns
    return sequence, previous_ns


def _run_hid(
    args: argparse.Namespace,
    hub: TelemetryHub,
    recorder: Recorder,
    started: float,
    stop_requested: Callable[[], bool],
) -> tuple[int, int | None]:
    try:
        from head_tracker_hid import (
            HeadTrackerError,
            HidDependencyError,
            HidHeadTracker,
            HidReportError,
        )
    except ModuleNotFoundError as exc:
        if exc.name == "hid":
            raise RuntimeError(
                "hidapi is not installed; run setup.ps1 or scripts/linux/setup.sh"
            ) from exc
        raise

    sequence = 0
    previous_ns: int | None = None
    last_error = ""
    consecutive_failures = 0
    tracker = HidHeadTracker(
        vendor_id=args.vendor_id,
        product_id=args.product_id,
        axis_map=args.axis_map,
        invert=args.invert,
        smoothing=args.smoothing,
    )
    while not stop_requested() and not _deadline_reached(started, args.seconds) and not (
        args.count and sequence >= args.count
    ):
        retry_needed = False
        try:
            if stop_requested():
                break
            _publish_status(
                hub,
                "searching",
                "Android Head Tracker HIDを検索しています",
            )
            metadata = tracker.open()
            if stop_requested():
                break
            name = (
                metadata.get("device")
                or metadata.get("product_string")
                or "WF-1000XM6"
            ) if metadata else "WF-1000XM6"
            print(f"Connected directly through HID: {name}", file=sys.stderr)
            _publish_status(hub, "connected", f"接続済み: {name}", device=name)
            last_error = ""
            last_sample = time.monotonic()
            while not stop_requested() and not _deadline_reached(started, args.seconds) and not (
                args.count and sequence >= args.count
            ):
                sample = tracker.read(timeout_ms=500)
                if stop_requested():
                    break
                if sample is None:
                    if _idle_timed_out(
                        last_sample,
                        time.monotonic(),
                        args.idle_reconnect_seconds,
                    ):
                        raise HidStreamStalledError(
                            "HID input reports stopped; reopening the device"
                        )
                    continue
                last_sample = time.monotonic()
                received_ns = time.monotonic_ns()
                sequence += 1
                capture = _capture_info(
                    sequence=sequence,
                    received_ns=received_ns,
                    previous_ns=previous_ns,
                    source_version=SOURCE_VERSION,
                    axis_map=args.axis_map,
                    invert=args.invert,
                    smoothing=args.smoothing,
                )
                previous_ns = received_ns
                recorder.write(sample, capture)
                hub.publish("sample", _capture_envelope(sample, capture))
                consecutive_failures = 0
        except KeyboardInterrupt:
            raise
        except HidDependencyError as exc:
            # Installing a package cannot be fixed by reconnecting Bluetooth.
            raise RuntimeError(str(exc)) from exc
        except ModuleNotFoundError as exc:
            if exc.name == "hid":
                raise RuntimeError(
                    "hidapi is not installed; run setup.ps1 or scripts/linux/setup.sh"
                ) from exc
            raise
        except (HeadTrackerError, HidReportError, HidStreamStalledError) as exc:
            if not stop_requested():
                retry_needed = True
                consecutive_failures += 1
                message = str(exc) or type(exc).__name__
                _publish_status(hub, "searching", f"HIDを利用できません: {message}")
                if message != last_error:
                    print(f"HID unavailable: {message}", file=sys.stderr)
                    last_error = message
        finally:
            tracker.close()
        if retry_needed and not stop_requested():
            delay = _reconnect_delay(
                args.reconnect_seconds,
                args.reconnect_max_seconds,
                consecutive_failures,
            )
            _publish_status(
                hub,
                "searching",
                f"{delay:g}秒後にHIDへ再接続します",
                retrySeconds=delay,
            )
            end = time.monotonic() + delay
            while (
                time.monotonic() < end
                and not stop_requested()
                and not _deadline_reached(started, args.seconds)
            ):
                time.sleep(min(0.1, end - time.monotonic()))
    return sequence, previous_ns


def run(
    args: argparse.Namespace,
    external_stop: threading.Event | None = None,
) -> int:
    _validate_args(args)
    output = None
    if not args.no_record:
        if args.output:
            output = args.output
        elif args.replay is None:
            output = _default_output()

    hub = TelemetryHub(queue_size=64, max_clients=4, heartbeat_interval=10.0)
    server = LiveWebServer(
        hub,
        host="127.0.0.1",
        port=args.http_port,
        web_root=ROOT / "web",
    )
    url = server.start()
    print(f"Live dashboard: {url}", file=sys.stderr)
    if output:
        print(f"Recording: {output}", file=sys.stderr)
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except webbrowser.Error:
            pass

    def stop_requested() -> bool:
        return server.shutdown_requested() or bool(
            external_stop is not None and external_stop.is_set()
        )

    started = time.monotonic()
    sequence = 0
    recorder = Recorder(output)
    try:
        with recorder:
            if args.replay:
                sequence, _ = _run_replay(
                    args, hub, recorder, started, stop_requested
                )
                if not stop_requested():
                    _publish_status(hub, "complete", "リプレイが完了しました")
                if not args.exit_after_replay and not stop_requested():
                    print(
                        "Replay complete; the dashboard remains open. Ctrl-C to stop.",
                        file=sys.stderr,
                    )
                    while (
                        not stop_requested()
                        and not _deadline_reached(started, args.seconds)
                    ):
                        time.sleep(0.2)
            else:
                sequence, _ = _run_hid(
                    args, hub, recorder, started, stop_requested
                )
        # HID has been released and Recorder.__exit__ has completed its final
        # fsync before a browser is told that shutdown is complete.
        if server.shutdown_requested():
            _publish_status(hub, "stopped", "画面の操作で正常終了しました")
            print("Stopped from dashboard.", file=sys.stderr)
        elif external_stop is not None and external_stop.is_set():
            _publish_status(hub, "stopped", "終了シグナルで正常終了しました")
            print("Stopped by termination signal.", file=sys.stderr)
    except KeyboardInterrupt:
        _publish_status(hub, "stopped", "ユーザー操作で停止しました")
        print("\nStopped by user.", file=sys.stderr)
    finally:
        # Give connected EventSource clients a chance to consume the final state.
        time.sleep(0.05)
        hub.close()
        server.stop()
    sequence = max(sequence, recorder.records_written)
    print(f"Processed {sequence} sample(s).", file=sys.stderr)
    return 0


def main(argv: Iterable[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    stop_event = threading.Event()
    previous_sigterm: Any = None
    signal_installed = False
    try:
        previous_sigterm = signal.getsignal(signal.SIGTERM)

        def stop_on_sigterm(_signum: int, _frame: Any) -> None:
            stop_event.set()

        signal.signal(signal.SIGTERM, stop_on_sigterm)
        signal_installed = True
    except (AttributeError, ValueError):
        # Signal handlers can only be installed by the main thread.
        pass
    try:
        try:
            return run(args, stop_event)
        except (OSError, RuntimeError, ValueError) as exc:
            parser.error(str(exc))
    finally:
        if signal_installed:
            signal.signal(signal.SIGTERM, previous_sigterm)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
