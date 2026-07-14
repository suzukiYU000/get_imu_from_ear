#!/usr/bin/env bash
# Recover the BlueZ state where audio reconnects but the HID UHID node does not.
set -u

missing_checks=0
device_mac=""

sony_hidraw_ready() {
  grep -q 'HID_ID=0005:0000054C:00000F86' \
    /sys/class/hidraw/hidraw*/device/uevent 2>/dev/null
}

find_device() {
  timeout 5 bluetoothctl devices 2>/dev/null |
    awk '$1 == "Device" && $3 == "WF-1000XM6" {print $2; exit}'
}

while sleep 5; do
  command -v bluetoothctl >/dev/null 2>&1 || continue
  if sony_hidraw_ready; then
    missing_checks=0
    continue
  fi

  ((missing_checks += 1))
  [[ -n "$device_mac" ]] || device_mac="$(find_device)"
  [[ -n "$device_mac" ]] || continue

  adapter="$(timeout 5 bluetoothctl show 2>/dev/null || true)"
  if ! grep -Fq $'\tPowered: yes' <<<"$adapter"; then
    echo "Bluetooth watchdog: powering on the adapter." >&2
    timeout 10 bluetoothctl power on >/dev/null 2>&1 || true
    continue
  fi

  info="$(timeout 5 bluetoothctl info "$device_mac" 2>/dev/null || true)"
  if ! grep -Fq $'\tConnected: yes' <<<"$info"; then
    echo "Bluetooth watchdog: reconnecting WF-1000XM6." >&2
    timeout 15 bluetoothctl connect "$device_mac" >/dev/null 2>&1 || true
    missing_checks=0
    continue
  fi

  # A Classic Bluetooth connection can be up while only the audio profiles
  # are attached.  Give BlueZ two checks, then rebuild all profile channels.
  if ((missing_checks >= 2)); then
    echo "Bluetooth watchdog: HID profile is missing; rebuilding the connection." >&2
    timeout 10 bluetoothctl disconnect "$device_mac" >/dev/null 2>&1 || true
    sleep 2
    timeout 15 bluetoothctl connect "$device_mac" >/dev/null 2>&1 || true
    missing_checks=0
  fi
done
