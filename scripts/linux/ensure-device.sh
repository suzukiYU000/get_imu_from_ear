#!/usr/bin/env bash
# Best-effort preparation. The Python process remains responsible for retries.
set -u

if ! command -v bluetoothctl >/dev/null 2>&1; then
  echo "Warning: bluetoothctl was not found; skipping Bluetooth preflight." >&2
  exit 0
fi

if ! bluetoothctl show 2>/dev/null | grep -Fq $'\tPowered: yes'; then
  echo "Powering on the Bluetooth adapter..." >&2
  timeout 10 bluetoothctl power on >/dev/null 2>&1 || {
    echo "Warning: the Bluetooth adapter could not be powered on." >&2
    exit 0
  }
fi

device_mac="$(
  bluetoothctl devices 2>/dev/null |
    awk '$1 == "Device" && $3 == "WF-1000XM6" {print $2; exit}'
)"
if [[ -z "$device_mac" ]]; then
  echo "Warning: paired WF-1000XM6 was not found; the app will keep searching." >&2
  exit 0
fi

if ! bluetoothctl info "$device_mac" 2>/dev/null | grep -Fq $'\tConnected: yes'; then
  echo "Connecting WF-1000XM6 ($device_mac)..." >&2
  timeout 15 bluetoothctl connect "$device_mac" >/dev/null 2>&1 ||
    echo "Warning: initial Bluetooth connection failed; background retry will continue." >&2
fi

# Give BlueZ enough time to create its UHID/hidraw child before hidapi scans.
for _ in {1..30}; do
  if grep -q 'HID_ID=0005:0000054C:00000F86' \
      /sys/class/hidraw/hidraw*/device/uevent 2>/dev/null; then
    exit 0
  fi
  sleep 0.1
done
echo "Warning: WF-1000XM6 is connected but its hidraw node is not ready yet." >&2
exit 0
