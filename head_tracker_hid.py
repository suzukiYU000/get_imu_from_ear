#!/usr/bin/env python3
"""Portable Android Head Tracker HID acquisition.

The protocol and orientation code in this module are pure Python.  The optional
``hidapi`` dependency (whose import name is ``hid``) is loaded only when a
``HidApiTransport`` is instantiated, normally by :meth:`HidHeadTracker.open`.

Bluetooth pairing and the HID kernel transport remain the operating system's
responsibility.  On Windows this means the Microsoft inbox HID driver; on
native Linux it normally means BlueZ, HIDP, hidraw, and suitable udev access.
WSL does not normally own Windows' Bluetooth HID devices, so acquisition must
run in a Windows Python process when the headset is paired to Windows.
"""

from __future__ import annotations

import hashlib
import importlib
import math
import os
import time
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping, Sequence


SENSOR_PAGE = 0x20
OTHER_CUSTOM = 0x00E1
SENSOR_DESCRIPTION = 0x0308
PERSISTENT_UNIQUE_ID = 0x0302
REPORTING_STATE = 0x0316
REPORTING_NO_EVENTS = 0x0840
REPORTING_ALL_EVENTS = 0x0841
POWER_STATE = 0x0319
POWER_OFF = 0x0855
POWER_FULL = 0x0851
REPORT_INTERVAL = 0x030E
ROTATION_VECTOR = 0x0544
ANGULAR_VELOCITY = 0x0545
RESET_COUNTER = 0x0546
ACCELERATION_VECTOR = 0x0452
ACCELERATION_X = 0x0453
ACCELERATION_Y = 0x0454
ACCELERATION_Z = 0x0455
ANDROID_HEAD_TRACKER_MARKER = "#AndroidHeadTracker#"

SONY_VENDOR_ID = 0x054C
WF_1000XM6_PRODUCT_ID = 0x0F86

# Exact 170-byte descriptor read from the WF-1000XM6 SDP HIDDescriptorList on
# 2026-07-14.  It is used only as a narrow fallback for VID:PID 054C:0F86 when
# an older Python hidapi binding cannot return a report descriptor.  Normally
# the live descriptor is parsed so report IDs and field layouts are not fixed.
WF_1000XM6_REPORT_DESCRIPTOR = bytes.fromhex(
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
WF_1000XM6_DESCRIPTOR_SHA256 = (
    "cbac207994e0070fdd2aa1e6bb654d3b31f10f3a0c671c86ee0106a4e2169f65"
)


class HeadTrackerError(RuntimeError):
    """Base error for acquisition failures."""


class HidDependencyError(HeadTrackerError):
    """The optional hidapi Python binding is unavailable or incompatible."""


class HidDeviceNotFoundError(HeadTrackerError):
    """No accessible Android Head Tracker HID collection was found."""


class HidTransportError(HeadTrackerError):
    """The operating-system HID transport failed."""


class HidDescriptorError(ValueError):
    """A malformed or unsupported HID report descriptor was encountered."""


class HidReportError(ValueError):
    """A HID input or feature report does not match its descriptor."""


def _signed(value: int, byte_count: int) -> int:
    if byte_count <= 0:
        return 0
    bits = byte_count * 8
    sign = 1 << (bits - 1)
    mask = (1 << bits) - 1
    value &= mask
    return (value ^ sign) - sign


def _unit_exponent(value: int) -> int:
    nibble = value & 0x0F
    return nibble - 16 if nibble >= 8 else nibble


@dataclass(frozen=True)
class HidField:
    """One descriptor-defined Input, Output, or Feature main item.

    ``bit_offset`` starts at the first payload bit and therefore excludes the
    leading report-ID byte.  A vector main item is represented by one field
    whose ``count`` is greater than one.
    """

    report_type: str
    report_id: int
    usage_page: int | None
    usage: int | None
    selectors: tuple[int, ...]
    bit_offset: int
    bit_size: int
    count: int
    logical_min: int
    logical_max: int
    physical_min: int
    physical_max: int
    unit_exponent: int
    unit: int
    flags: int

    @property
    def is_constant(self) -> bool:
        return bool(self.flags & 0x01)

    @property
    def is_variable(self) -> bool:
        return bool(self.flags & 0x02)

    @property
    def end_bit(self) -> int:
        return self.bit_offset + self.bit_size * self.count

    def _payload(self, report: bytes | bytearray | Sequence[int]) -> bytes:
        data = bytes(report)
        if self.report_id:
            if not data or data[0] != self.report_id:
                actual = None if not data else data[0]
                raise HidReportError(
                    f"expected report ID {self.report_id}, got {actual}"
                )
            data = data[1:]
        if len(data) * 8 < self.end_bit:
            raise HidReportError(
                f"short {self.report_type} report {self.report_id}: "
                f"need {self.end_bit} payload bits, got {len(data) * 8}"
            )
        return data

    def raw_values(self, report: bytes | bytearray | Sequence[int]) -> list[int]:
        payload = self._payload(report)
        packed = int.from_bytes(payload, "little")
        mask = (1 << self.bit_size) - 1 if self.bit_size else 0
        result: list[int] = []
        for index in range(self.count):
            raw = (packed >> (self.bit_offset + index * self.bit_size)) & mask
            if self.logical_min < 0 and self.bit_size:
                sign = 1 << (self.bit_size - 1)
                raw = (raw ^ sign) - sign
            result.append(raw)
        return result

    def scale(self, raw: int) -> float:
        if self.logical_max == self.logical_min or (
            self.physical_min == 0 and self.physical_max == 0
        ):
            return float(raw)
        fraction = (raw - self.logical_min) / (
            self.logical_max - self.logical_min
        )
        physical = self.physical_min + fraction * (
            self.physical_max - self.physical_min
        )
        return physical * (10.0**self.unit_exponent)

    def values(self, report: bytes | bytearray | Sequence[int]) -> list[float]:
        return [self.scale(raw) for raw in self.raw_values(report)]

    def raw_for_physical(self, value: float) -> int:
        scale = 10.0**self.unit_exponent
        low = self.physical_min * scale
        high = self.physical_max * scale
        if high == low or self.logical_max == self.logical_min:
            raw = int(round(value))
        else:
            fraction = (value - low) / (high - low)
            raw = int(
                round(
                    self.logical_min
                    + fraction * (self.logical_max - self.logical_min)
                )
            )
        return max(self.logical_min, min(self.logical_max, raw))

    def raw_for_selector(self, selector_usage: int) -> int:
        try:
            index = self.selectors.index(selector_usage)
        except ValueError as exc:
            raise HidDescriptorError(
                f"usage 0x{selector_usage:04X} is not a selector for "
                f"0x{(self.usage or 0):04X}"
            ) from exc
        raw = self.logical_min + index
        if raw > self.logical_max:
            raise HidDescriptorError("selector lies outside the logical range")
        return raw

    def write_raw(
        self, report: bytearray, raw: int, *, value_index: int = 0
    ) -> None:
        if not 0 <= value_index < self.count:
            raise IndexError("value_index outside HID field")
        prefix = 1 if self.report_id else 0
        needed = prefix + (self.end_bit + 7) // 8
        if len(report) < needed:
            report.extend(b"\x00" * (needed - len(report)))
        if self.report_id:
            if report[0] not in (0, self.report_id):
                raise HidReportError(
                    f"cannot write report ID {self.report_id} into ID {report[0]}"
                )
            report[0] = self.report_id
        payload = bytearray(report[prefix:])
        packed = int.from_bytes(payload, "little")
        offset = self.bit_offset + value_index * self.bit_size
        mask = ((1 << self.bit_size) - 1) << offset
        encoded = raw & ((1 << self.bit_size) - 1)
        packed = (packed & ~mask) | (encoded << offset)
        payload[:] = packed.to_bytes(len(payload), "little")
        report[prefix:] = payload


@dataclass(frozen=True)
class _GlobalState:
    usage_page: int = 0
    logical_min: int = 0
    logical_max: int = 0
    physical_min: int = 0
    physical_max: int = 0
    unit_exponent: int = 0
    unit: int = 0
    report_size: int = 0
    report_id: int = 0
    report_count: int = 0


@dataclass(frozen=True)
class _Collection:
    kind: int
    usage_page: int | None
    usage: int | None


@dataclass(frozen=True)
class HidReportDescriptor:
    raw: bytes
    fields: tuple[HidField, ...]
    top_level_usages: tuple[tuple[int, int], ...]

    def has_top_level_usage(self, usage_page: int, usage: int) -> bool:
        return (usage_page, usage) in self.top_level_usages

    def find(
        self, report_type: str, usage_page: int, usage: int
    ) -> HidField | None:
        for field in self.fields:
            if (
                field.report_type == report_type
                and field.usage_page == usage_page
                and field.usage == usage
            ):
                return field
        return None

    def require(
        self, report_type: str, usage_page: int, usage: int
    ) -> HidField:
        field = self.find(report_type, usage_page, usage)
        if field is None:
            raise HidDescriptorError(
                f"descriptor lacks {report_type} usage "
                f"0x{usage_page:04X}:0x{usage:04X}"
            )
        return field

    def report_length(self, report_type: str, report_id: int) -> int:
        end = max(
            (
                field.end_bit
                for field in self.fields
                if field.report_type == report_type
                and field.report_id == report_id
            ),
            default=0,
        )
        return (1 if report_id else 0) + (end + 7) // 8

    def max_report_length(self, report_type: str) -> int:
        ids = {
            field.report_id
            for field in self.fields
            if field.report_type == report_type
        }
        return max((self.report_length(report_type, item) for item in ids), default=0)

    def report_ids(self, report_type: str) -> tuple[int, ...]:
        return tuple(
            sorted(
                {
                    field.report_id
                    for field in self.fields
                    if field.report_type == report_type
                }
            )
        )

    def decode_report(
        self, report_type: str, report: bytes | bytearray | Sequence[int]
    ) -> dict[tuple[int, int], list[float]]:
        data = bytes(report)
        report_id = data[0] if data and any(
            field.report_id for field in self.fields if field.report_type == report_type
        ) else 0
        result: dict[tuple[int, int], list[float]] = {}
        for field in self.fields:
            if (
                field.report_type != report_type
                or field.report_id != report_id
                or field.usage_page is None
                or field.usage is None
            ):
                continue
            result[(field.usage_page, field.usage)] = field.values(data)
        return result


def parse_report_descriptor(data: bytes | bytearray | Sequence[int]) -> HidReportDescriptor:
    """Parse HID short items needed by the Android Head Tracker profile.

    The implementation retains report bit offsets, signed logical/physical
    ranges, HID unit exponents, vectors, array selectors, global push/pop, and
    local usage ranges.  Unsupported long items are skipped as HID specifies.
    """

    raw = bytes(data)
    if not raw:
        raise HidDescriptorError("empty HID report descriptor")
    state = _GlobalState()
    state_stack: list[_GlobalState] = []
    collections: list[_Collection] = []
    top_level: list[tuple[int, int]] = []
    fields: list[HidField] = []
    offsets: dict[tuple[str, int], int] = {}
    usages: list[tuple[int, int]] = []
    usage_min: tuple[int, int] | None = None
    usage_max: tuple[int, int] | None = None

    def clear_local() -> None:
        nonlocal usages, usage_min, usage_max
        usages = []
        usage_min = None
        usage_max = None

    def decode_usage(value: int, byte_count: int) -> tuple[int, int]:
        if byte_count == 4:
            return ((value >> 16) & 0xFFFF, value & 0xFFFF)
        return (state.usage_page, value)

    def expanded_usages() -> list[tuple[int, int]]:
        result = list(usages)
        if usage_min is not None and usage_max is not None:
            if usage_min[0] != usage_max[0] or usage_max[1] < usage_min[1]:
                raise HidDescriptorError("invalid HID usage range")
            if usage_max[1] - usage_min[1] > 4096:
                raise HidDescriptorError("unreasonably large HID usage range")
            result.extend(
                (usage_min[0], item)
                for item in range(usage_min[1], usage_max[1] + 1)
            )
        return result

    index = 0
    while index < len(raw):
        prefix = raw[index]
        index += 1
        if prefix == 0xFE:
            if index + 2 > len(raw):
                raise HidDescriptorError("truncated HID long item")
            size = raw[index]
            index += 2  # size and long-item tag
            if index + size > len(raw):
                raise HidDescriptorError("truncated HID long-item payload")
            index += size
            continue
        size_code = prefix & 0x03
        size = 4 if size_code == 3 else size_code
        if index + size > len(raw):
            raise HidDescriptorError("truncated HID short item")
        item_bytes = raw[index : index + size]
        index += size
        value = int.from_bytes(item_bytes, "little") if size else 0
        item_type = (prefix >> 2) & 0x03
        tag = (prefix >> 4) & 0x0F

        if item_type == 1:  # Global
            if tag == 0:
                state = replace(state, usage_page=value)
            elif tag == 1:
                state = replace(state, logical_min=_signed(value, size))
            elif tag == 2:
                maximum = _signed(value, size) if state.logical_min < 0 else value
                state = replace(state, logical_max=maximum)
            elif tag == 3:
                state = replace(state, physical_min=_signed(value, size))
            elif tag == 4:
                maximum = _signed(value, size) if state.physical_min < 0 else value
                state = replace(state, physical_max=maximum)
            elif tag == 5:
                state = replace(state, unit_exponent=_unit_exponent(value))
            elif tag == 6:
                state = replace(state, unit=value)
            elif tag == 7:
                state = replace(state, report_size=value)
            elif tag == 8:
                if value == 0 or value > 255:
                    raise HidDescriptorError(f"invalid report ID {value}")
                state = replace(state, report_id=value)
            elif tag == 9:
                state = replace(state, report_count=value)
            elif tag == 10:
                state_stack.append(state)
            elif tag == 11:
                if not state_stack:
                    raise HidDescriptorError("global Pop without Push")
                state = state_stack.pop()
            continue

        if item_type == 2:  # Local
            if tag == 0:
                usages.append(decode_usage(value, size))
            elif tag == 1:
                usage_min = decode_usage(value, size)
            elif tag == 2:
                usage_max = decode_usage(value, size)
            continue

        if item_type != 0:  # Reserved
            continue

        local = expanded_usages()
        if tag == 10:  # Collection
            selected = local[0] if local else (state.usage_page, 0)
            if not collections and selected[1]:
                top_level.append(selected)
            collections.append(_Collection(value, selected[0], selected[1]))
            clear_local()
            continue
        if tag == 12:  # End Collection
            if not collections:
                raise HidDescriptorError("End Collection without Collection")
            collections.pop()
            clear_local()
            continue
        if tag not in (8, 9, 11):
            clear_local()
            continue

        report_type = {8: "input", 9: "output", 11: "feature"}[tag]
        bit_count = state.report_size * state.report_count
        if state.report_count and not state.report_size:
            raise HidDescriptorError("nonzero Report Count with zero Report Size")
        key = (report_type, state.report_id)
        start = offsets.get(key, 0)
        variable = bool(value & 0x02)

        if variable and len(local) > 1 and len(local) == state.report_count:
            for item_index, (page, usage) in enumerate(local):
                fields.append(
                    HidField(
                        report_type,
                        state.report_id,
                        page,
                        usage,
                        (),
                        start + item_index * state.report_size,
                        state.report_size,
                        1,
                        state.logical_min,
                        state.logical_max,
                        state.physical_min,
                        state.physical_max,
                        state.unit_exponent,
                        state.unit,
                        value,
                    )
                )
        else:
            if variable and local:
                page, usage = local[0]
                selectors: tuple[int, ...] = ()
            elif not variable and collections:
                parent = collections[-1]
                page, usage = parent.usage_page, parent.usage
                selectors = tuple(item_usage for _, item_usage in local)
            elif local:
                page, usage = local[0]
                selectors = tuple(item_usage for _, item_usage in local)
            else:
                page, usage = (None, None)
                selectors = ()
            fields.append(
                HidField(
                    report_type,
                    state.report_id,
                    page,
                    usage,
                    selectors,
                    start,
                    state.report_size,
                    state.report_count,
                    state.logical_min,
                    state.logical_max,
                    state.physical_min,
                    state.physical_max,
                    state.unit_exponent,
                    state.unit,
                    value,
                )
            )
        offsets[key] = start + bit_count
        clear_local()

    if collections:
        raise HidDescriptorError("unterminated HID Collection")
    if state_stack:
        raise HidDescriptorError("unterminated HID global Push")
    return HidReportDescriptor(raw, tuple(fields), tuple(top_level))


def configure_android_feature_reports(
    descriptor: HidReportDescriptor,
    existing_reports: Mapping[int, bytes | bytearray | Sequence[int]],
    interval_seconds: float | None = None,
) -> dict[int, bytes]:
    """Set Android Head Tracker reporting, power, and interval feature fields.

    Existing buffers are copied and only descriptor-owned bits are changed.
    Consequently unknown/reserved bytes survive.  ``interval_seconds=None``
    selects the descriptor's fastest physical interval.  Reports are returned
    by report ID; the caller performs the actual HID SetFeature operations.
    """

    reporting = descriptor.require("feature", SENSOR_PAGE, REPORTING_STATE)
    power = descriptor.require("feature", SENSOR_PAGE, POWER_STATE)
    interval = descriptor.require("feature", SENSOR_PAGE, REPORT_INTERVAL)
    targets = (reporting, power, interval)
    result: dict[int, bytearray] = {}
    for field in targets:
        if field.report_id not in result:
            supplied = existing_reports.get(field.report_id)
            if supplied is None:
                length = descriptor.report_length("feature", field.report_id)
                current = bytearray(max(1, length))
                if field.report_id:
                    current[0] = field.report_id
            else:
                current = bytearray(supplied)
                if not current:
                    raise HidReportError("empty feature report")
                if field.report_id and current[0] != field.report_id:
                    raise HidReportError(
                        f"feature report key {field.report_id} contains ID {current[0]}"
                    )
            result[field.report_id] = current

    reporting.write_raw(
        result[reporting.report_id],
        reporting.raw_for_selector(REPORTING_ALL_EVENTS),
    )
    power.write_raw(result[power.report_id], power.raw_for_selector(POWER_FULL))

    physical_low = interval.physical_min * (10.0**interval.unit_exponent)
    physical_high = interval.physical_max * (10.0**interval.unit_exponent)
    fastest = min(physical_low, physical_high)
    requested = fastest if interval_seconds is None else float(interval_seconds)
    if not math.isfinite(requested) or requested <= 0:
        raise ValueError("interval_seconds must be finite and positive")
    allowed_low, allowed_high = sorted((physical_low, physical_high))
    requested = min(allowed_high, max(allowed_low, requested))
    interval.write_raw(
        result[interval.report_id], interval.raw_for_physical(requested)
    )
    return {report_id: bytes(report) for report_id, report in result.items()}


def _feature_configuration_matches(
    descriptor: HidReportDescriptor,
    reports: Mapping[int, Sequence[int]],
    expected: Mapping[int, Sequence[int]],
) -> bool:
    for usage in (REPORTING_STATE, POWER_STATE, REPORT_INTERVAL):
        field = descriptor.require("feature", SENSOR_PAGE, usage)
        report = reports.get(field.report_id)
        expected_report = expected.get(field.report_id)
        if (
            report is None
            or expected_report is None
            or field.raw_values(report)[0]
            != field.raw_values(expected_report)[0]
        ):
            return False
    return True


def _description_from_report(
    descriptor: HidReportDescriptor, report: Sequence[int]
) -> str:
    field = descriptor.require("feature", SENSOR_PAGE, SENSOR_DESCRIPTION)
    values = field.raw_values(report)
    raw = bytes(item & 0xFF for item in values)
    return raw.split(b"\0", 1)[0].decode("ascii", errors="strict")


def _candidate_value(candidate: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in candidate:
            return candidate[name]
    return None


class HidApiTransport:
    """Thin reconnect-friendly wrapper around the optional cython-hidapi API."""

    def __init__(self, hid_module: Any | None = None) -> None:
        if hid_module is None:
            try:
                hid_module = importlib.import_module("hid")
            except ImportError as exc:
                raise HidDependencyError(
                    "Python hidapi is required for live capture; install "
                    "cython-hidapi 0.15 or later (package name: hidapi)"
                ) from exc
        self._hid = hid_module
        self._device: Any | None = None

    def list_candidates(
        self, vendor_id: int | None = None, product_id: int | None = None
    ) -> list[dict[str, Any]]:
        try:
            devices = self._hid.enumerate(vendor_id or 0, product_id or 0)
        except Exception as exc:
            raise HidTransportError(f"hidapi enumeration failed: {exc}") from exc
        result: list[dict[str, Any]] = []
        for raw in devices or ():
            candidate = dict(raw)
            page = _candidate_value(candidate, "usage_page", "usagePage")
            usage = _candidate_value(candidate, "usage")
            if page != SENSOR_PAGE or usage != OTHER_CUSTOM:
                continue
            if vendor_id is not None and candidate.get("vendor_id") != vendor_id:
                continue
            if product_id is not None and candidate.get("product_id") != product_id:
                continue
            result.append(candidate)
        return result

    def open_path(self, path: bytes | str) -> None:
        self.close()
        try:
            factory = getattr(self._hid, "device", None)
            if factory is not None:
                device = factory()
                encoded = os.fsencode(path) if isinstance(path, str) else path
                device.open_path(encoded)
            else:
                device_class = getattr(self._hid, "Device")
                device = device_class(path=path)
        except Exception as exc:
            raise HidTransportError(f"could not open HID path: {exc}") from exc
        self._device = device

    def get_report_descriptor(self) -> bytes:
        if self._device is None:
            raise HidTransportError("HID device is not open")
        getter = getattr(self._device, "get_report_descriptor", None)
        if getter is None:
            raise HidDependencyError(
                "installed hidapi binding does not expose get_report_descriptor()"
            )
        try:
            return bytes(getter())
        except Exception as exc:
            raise HidTransportError(f"could not read report descriptor: {exc}") from exc

    def get_feature_report(self, report_id: int, length: int) -> bytes:
        if self._device is None:
            raise HidTransportError("HID device is not open")
        try:
            return bytes(self._device.get_feature_report(report_id, length))
        except Exception as exc:
            raise HidTransportError(
                f"GetFeature report {report_id} failed: {exc}"
            ) from exc

    def send_feature_report(self, report: Sequence[int]) -> None:
        if self._device is None:
            raise HidTransportError("HID device is not open")
        payload = bytes(report)
        try:
            written = self._device.send_feature_report(payload)
        except Exception as exc:
            raise HidTransportError(
                f"SetFeature report {payload[0] if payload else '?'} failed: {exc}"
            ) from exc
        if written is not None and written < 0:
            raise HidTransportError("hidapi rejected feature report")

    def read(self, length: int, timeout_ms: int) -> bytes:
        if self._device is None:
            raise HidTransportError("HID device is not open")
        try:
            return bytes(self._device.read(length, timeout_ms))
        except Exception as exc:
            # Closing here makes a subsequent HidHeadTracker.open() independent
            # from a stale hidapi handle after Bluetooth reconnects.
            self.close()
            raise HidTransportError(f"HID input read failed: {exc}") from exc

    def close(self) -> None:
        device, self._device = self._device, None
        if device is not None:
            try:
                device.close()
            except Exception:
                pass


def _normalize(q: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    norm = math.sqrt(sum(value * value for value in q))
    if norm < 1e-12:
        return (1.0, 0.0, 0.0, 0.0)
    return tuple(value / norm for value in q)  # type: ignore[return-value]


def _conjugate(q: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    return (q[0], -q[1], -q[2], -q[3])


def _multiply(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return _normalize(
        (
            aw * bw - ax * bx - ay * by - az * bz,
            aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
        )
    )


def _rotation_vector_to_quaternion(
    vector: Sequence[float],
) -> tuple[float, float, float, float]:
    x, y, z = vector
    angle = math.sqrt(x * x + y * y + z * z)
    if angle < 1e-12:
        return (1.0, 0.0, 0.0, 0.0)
    scale = math.sin(angle / 2.0) / angle
    return _normalize((math.cos(angle / 2.0), x * scale, y * scale, z * scale))


def _quaternion_to_rotation_vector(
    quaternion: tuple[float, float, float, float]
) -> tuple[float, float, float]:
    q = _normalize(quaternion)
    if q[0] < 0:
        q = tuple(-value for value in q)  # type: ignore[assignment]
    half = math.acos(max(-1.0, min(1.0, q[0])))
    sine = math.sin(half)
    if abs(sine) < 1e-12:
        return (0.0, 0.0, 0.0)
    factor = 2.0 * half / sine
    return (q[1] * factor, q[2] * factor, q[3] * factor)


def _slerp(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    amount: float,
) -> tuple[float, float, float, float]:
    a, b = _normalize(a), _normalize(b)
    amount = max(0.0, min(1.0, amount))
    dot = sum(left * right for left, right in zip(a, b))
    if dot < 0:
        b = tuple(-value for value in b)  # type: ignore[assignment]
        dot = -dot
    if dot > 0.9995:
        return _normalize(tuple(x + amount * (y - x) for x, y in zip(a, b)))  # type: ignore[arg-type]
    theta = math.acos(max(-1.0, min(1.0, dot)))
    denominator = math.sin(theta)
    left = math.sin((1.0 - amount) * theta) / denominator
    right = math.sin(amount * theta) / denominator
    return _normalize(
        tuple(left * x + right * y for x, y in zip(a, b))  # type: ignore[arg-type]
    )


def _quaternion_to_ypr(
    quaternion: tuple[float, float, float, float]
) -> tuple[float, float, float]:
    w, x, y, z = _normalize(quaternion)
    sin_roll = 2.0 * (w * x + y * z)
    cos_roll = 1.0 - 2.0 * (x * x + y * y)
    sin_pitch = max(-1.0, min(1.0, 2.0 * (w * y - z * x)))
    sin_yaw = 2.0 * (w * z + x * y)
    cos_yaw = 1.0 - 2.0 * (y * y + z * z)
    degrees = 180.0 / math.pi
    return (
        math.atan2(sin_yaw, cos_yaw) * degrees,
        math.asin(sin_pitch) * degrees,
        math.atan2(sin_roll, cos_roll) * degrees,
    )


class _OrientationPipeline:
    def __init__(self, axis_map: str, invert: str, smoothing: float) -> None:
        order = tuple("XYZ".index(axis) for axis in axis_map)
        inverted = set() if invert == "none" else set(invert)
        self._order = order
        self._sign = tuple(-1.0 if axis in inverted else 1.0 for axis in "XYZ")
        self._smoothing = smoothing
        self._filtered: tuple[float, float, float, float] | None = None
        self._center: tuple[float, float, float, float] | None = None
        self._output: tuple[float, float, float, float] | None = None
        self._resume_orientation: tuple[float, float, float, float] | None = None

    def reset(self) -> None:
        self._filtered = None
        self._center = None
        self._output = None
        self._resume_orientation = None

    def resume_after_discontinuity(self) -> None:
        """Keep the displayed pose while adopting a restarted device frame."""
        self._resume_orientation = self._output
        self._filtered = None
        self._center = None

    def remap(self, vector: Sequence[float]) -> tuple[float, float, float]:
        return tuple(
            float(vector[source]) * self._sign[index]
            for index, source in enumerate(self._order)
        )  # type: ignore[return-value]

    def process(
        self, rotation: Sequence[float]
    ) -> tuple[
        tuple[float, float, float],
        tuple[float, float, float, float],
        tuple[float, float, float],
    ]:
        raw = _rotation_vector_to_quaternion(self.remap(rotation))
        if self._resume_orientation is not None:
            self._filtered = raw
            # center^-1 * raw = previous output
            self._center = _multiply(
                raw, _conjugate(self._resume_orientation)
            )
            self._resume_orientation = None
        elif self._filtered is None:
            self._filtered = raw
            self._center = raw
        else:
            self._filtered = _slerp(self._filtered, raw, self._smoothing)
        assert self._center is not None
        orientation = _multiply(_conjugate(self._center), self._filtered)
        self._output = orientation
        return (
            _quaternion_to_rotation_vector(orientation),
            orientation,
            _quaternion_to_ypr(orientation),
        )


def _validate_configuration(axis_map: str, invert: str, smoothing: float) -> tuple[str, str, float]:
    axis_map = axis_map.upper()
    if len(axis_map) != 3 or set(axis_map) != set("XYZ"):
        raise ValueError("axis_map must be a permutation of XYZ")
    invert = invert.lower()
    if invert == "none":
        normalized_invert = "none"
    else:
        invert = invert.upper()
        if not invert or len(set(invert)) != len(invert) or not set(invert) <= set("XYZ"):
            raise ValueError("invert must be none or a unique combination of XYZ")
        normalized_invert = invert
    smoothing = float(smoothing)
    if not math.isfinite(smoothing) or not 0.0 < smoothing <= 1.0:
        raise ValueError("smoothing must be greater than zero and at most 1.0")
    return axis_map, normalized_invert, smoothing


class HidHeadTracker:
    """High-level Android Head Tracker reader returning telemetry schema v2."""

    def __init__(
        self,
        vendor_id: int | None = None,
        product_id: int | None = None,
        axis_map: str = "XYZ",
        invert: str = "none",
        smoothing: float = 1.0,
    ) -> None:
        self.vendor_id = vendor_id
        self.product_id = product_id
        self.axis_map, self.invert, self.smoothing = _validate_configuration(
            axis_map, invert, smoothing
        )
        self._transport: HidApiTransport | None = None
        self._descriptor: HidReportDescriptor | None = None
        self._metadata: dict[str, Any] | None = None
        self._original_feature_reports: dict[int, bytes] = {}
        self._active_feature_reports: dict[int, bytes] = {}
        self._pipeline = _OrientationPipeline(
            self.axis_map, self.invert, self.smoothing
        )
        self._last_reset_counter: int | None = None
        self._sample_times: deque[float] = deque()

    def list_candidates(self) -> list[dict[str, Any]]:
        transport = HidApiTransport()
        return transport.list_candidates(self.vendor_id, self.product_id)

    def open(self) -> dict[str, Any]:
        if self._transport is not None and self._metadata is not None:
            return dict(self._metadata)
        transport = HidApiTransport()
        candidates = transport.list_candidates(self.vendor_id, self.product_id)
        if not candidates:
            raise HidDeviceNotFoundError(
                "no HID collection with Usage Page 0x20 / Usage 0xE1 was found"
            )
        failures: list[str] = []
        for candidate in candidates:
            original_reports: dict[int, bytes] = {}
            try:
                path = candidate.get("path")
                if path is None:
                    raise HidTransportError("candidate has no HID path")
                transport.open_path(path)
                try:
                    raw_descriptor = transport.get_report_descriptor()
                except HidDependencyError:
                    if (
                        candidate.get("vendor_id") == SONY_VENDOR_ID
                        and candidate.get("product_id") == WF_1000XM6_PRODUCT_ID
                    ):
                        raw_descriptor = WF_1000XM6_REPORT_DESCRIPTOR
                    else:
                        raise
                descriptor = parse_report_descriptor(raw_descriptor)
                if not descriptor.has_top_level_usage(SENSOR_PAGE, OTHER_CUSTOM):
                    raise HidDescriptorError("candidate is not an Other Custom sensor")
                descriptor.require("input", SENSOR_PAGE, ROTATION_VECTOR)

                maximum_feature = descriptor.max_report_length("feature")
                description_field = descriptor.require(
                    "feature", SENSOR_PAGE, SENSOR_DESCRIPTION
                )
                description_report = transport.get_feature_report(
                    description_field.report_id, maximum_feature
                )
                description = _description_from_report(
                    descriptor, description_report
                )
                if not description.startswith(ANDROID_HEAD_TRACKER_MARKER):
                    raise HidDescriptorError(
                        f"unexpected sensor description {description!r}"
                    )

                configuration_ids = {
                    descriptor.require("feature", SENSOR_PAGE, usage).report_id
                    for usage in (REPORTING_STATE, POWER_STATE, REPORT_INTERVAL)
                }
                existing = {
                    report_id: transport.get_feature_report(
                        report_id, maximum_feature
                    )
                    for report_id in configuration_ids
                }
                original_reports = dict(existing)
                configured = configure_android_feature_reports(
                    descriptor, existing
                )
                write_failures: list[str] = []
                for report_id, report in configured.items():
                    # Avoid a redundant SET_REPORT.  Apart from being cheaper,
                    # this matters for some Bluetooth HIDP implementations that
                    # apply a Feature Report but never acknowledge the request.
                    if existing.get(report_id) == report:
                        continue
                    try:
                        transport.send_feature_report(report)
                    except HidTransportError as exc:
                        # BlueZ 5.64's userspace HID path can return EIO after
                        # the headset has already accepted the report.  The
                        # authoritative result is the read-back below.
                        write_failures.append(str(exc))
                readback = {
                    report_id: transport.get_feature_report(
                        report_id, maximum_feature
                    )
                    for report_id in configuration_ids
                }
                if not _feature_configuration_matches(
                    descriptor, readback, configured
                ):
                    detail = (
                        f" ({'; '.join(write_failures)})"
                        if write_failures
                        else ""
                    )
                    raise HidTransportError(
                        "feature report readback did not match" + detail
                    )

                metadata = dict(candidate)
                metadata.update(
                    {
                        "device": _candidate_value(
                            candidate, "product_string", "product"
                        )
                        or (
                            "WF-1000XM6"
                            if candidate.get("vendor_id") == SONY_VENDOR_ID
                            and candidate.get("product_id")
                            == WF_1000XM6_PRODUCT_ID
                            else None
                        ),
                        "description": description,
                        "report_descriptor_sha256": hashlib.sha256(
                            raw_descriptor
                        ).hexdigest(),
                        "input_report_bytes": descriptor.max_report_length("input"),
                        "feature_write_acknowledged": not write_failures,
                    }
                )
                self._transport = transport
                self._descriptor = descriptor
                self._metadata = metadata
                self._original_feature_reports = original_reports
                self._active_feature_reports = dict(configured)
                self._pipeline.resume_after_discontinuity()
                self._sample_times.clear()
                return dict(metadata)
            except Exception as exc:
                failures.append(str(exc))
                for original in original_reports.values():
                    try:
                        transport.send_feature_report(original)
                    except Exception:
                        pass
                transport.close()
        raise HidDeviceNotFoundError(
            "no candidate could be opened as an Android Head Tracker: "
            + "; ".join(failures)
        )

    def read(self, timeout_ms: int = 500) -> dict[str, Any] | None:
        if timeout_ms < 0:
            raise ValueError("timeout_ms must be nonnegative")
        if self._transport is None or self._descriptor is None:
            raise HeadTrackerError("tracker is not open")
        try:
            report = self._transport.read(
                self._descriptor.max_report_length("input"), timeout_ms
            )
            if not report:
                return None
            decoded = self._descriptor.decode_report("input", report)
            rotation = decoded.get((SENSOR_PAGE, ROTATION_VECTOR))
            if rotation is None or len(rotation) != 3:
                raise HidReportError("input report has no 3-element rotation vector")
            gyro_values = decoded.get((SENSOR_PAGE, ANGULAR_VELOCITY))
            gyro = (
                list(self._pipeline.remap(gyro_values))
                if gyro_values is not None and len(gyro_values) == 3
                else None
            )
            acceleration_values = decoded.get((SENSOR_PAGE, ACCELERATION_VECTOR))
            if acceleration_values is not None and len(acceleration_values) == 3:
                acceleration = list(self._pipeline.remap(acceleration_values))
            else:
                axes = [
                    decoded.get((SENSOR_PAGE, usage))
                    for usage in (ACCELERATION_X, ACCELERATION_Y, ACCELERATION_Z)
                ]
                acceleration = (
                    list(
                        self._pipeline.remap(
                            [axis[0] for axis in axes if axis is not None]
                        )
                    )
                    if all(axis is not None and len(axis) == 1 for axis in axes)
                    else None
                )
            reset_values = decoded.get((SENSOR_PAGE, RESET_COUNTER), [0.0])
            reset_counter = int(round(reset_values[0])) & 0xFF
            if (
                self._last_reset_counter is not None
                and reset_counter != self._last_reset_counter
            ):
                self._pipeline.reset()
            self._last_reset_counter = reset_counter
            relative_vector, quaternion, ypr = self._pipeline.process(rotation)

            now = time.monotonic()
            self._sample_times.append(now)
            cutoff = now - 1.0
            while self._sample_times and self._sample_times[0] < cutoff:
                self._sample_times.popleft()
            if len(self._sample_times) >= 2:
                elapsed = self._sample_times[-1] - self._sample_times[0]
                packets_per_second = (
                    (len(self._sample_times) - 1) / elapsed if elapsed > 0 else 0.0
                )
            else:
                packets_per_second = 0.0
            device_name = None
            if self._metadata is not None:
                device_name = _candidate_value(
                    self._metadata, "device", "product_string", "product"
                )
            return {
                "version": 2,
                "device": device_name,
                "rotationVector": list(relative_vector),
                "quaternion": list(quaternion),
                "yprDegrees": list(ypr),
                "gyroscope": gyro,
                "accelerometer": acceleration,
                "angularVelocity": gyro,
                "resetCounter": reset_counter,
                "packetsPerSecond": packets_per_second,
                "receiveLatencyMs": -1.0,
            }
        except HidReportError:
            raise
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        transport, self._transport = self._transport, None
        if transport is not None:
            # Restore exactly the feature bytes observed before this process
            # enabled streaming. This is narrower and safer than guessing a
            # device-specific No Events / Power Off state.
            for report_id, original in self._original_feature_reports.items():
                if self._active_feature_reports.get(report_id) == original:
                    continue
                try:
                    transport.send_feature_report(original)
                except Exception:
                    # Bluetooth may already be gone; closing the stale handle
                    # must remain reliable during reconnect and shutdown.
                    pass
            transport.close()
        self._descriptor = None
        self._metadata = None
        self._original_feature_reports = {}
        self._active_feature_reports = {}
        self._sample_times.clear()

    def __enter__(self) -> "HidHeadTracker":
        self.open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()


def list_candidates(
    vendor_id: int | None = None, product_id: int | None = None
) -> list[dict[str, Any]]:
    """Enumerate Android Head Tracker HID collections through lazy hidapi."""

    return HidApiTransport().list_candidates(vendor_id, product_id)


__all__ = [
    "ANDROID_HEAD_TRACKER_MARKER",
    "ANGULAR_VELOCITY",
    "HeadTrackerError",
    "HidApiTransport",
    "HidDependencyError",
    "HidDescriptorError",
    "HidDeviceNotFoundError",
    "HidField",
    "HidHeadTracker",
    "HidReportDescriptor",
    "HidReportError",
    "HidTransportError",
    "OTHER_CUSTOM",
    "POWER_STATE",
    "REPORTING_STATE",
    "REPORT_INTERVAL",
    "RESET_COUNTER",
    "ROTATION_VECTOR",
    "SENSOR_PAGE",
    "WF_1000XM6_DESCRIPTOR_SHA256",
    "WF_1000XM6_REPORT_DESCRIPTOR",
    "configure_android_feature_reports",
    "list_candidates",
    "parse_report_descriptor",
]
