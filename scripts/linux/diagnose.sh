#!/usr/bin/env bash
set -u

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
venv="${VIRTUAL_ENV_DIR:-$root/.venv}"

echo "BlueZ: $(bluetoothd --version 2>/dev/null || echo unavailable)"
bluetoothctl show 2>/dev/null | grep -E 'Controller |Powered:' || true
bluetoothctl devices 2>/dev/null | grep -F 'WF-1000XM6' || true
grep -n '^[[:space:]]*UserspaceHID' /etc/bluetooth/input.conf 2>/dev/null ||
  echo "UserspaceHID is not explicitly enabled"

found=0
for event in /sys/class/hidraw/hidraw*/device/uevent; do
  [[ -e "$event" ]] || continue
  if grep -q 'HID_ID=0005:0000054C:00000F86' "$event"; then
    found=1
    node="/dev/$(basename "$(dirname "$(dirname "$event")")")"
    ls -l "$node"
    cat "$event"
    mode="$(stat -c '%a' "$node" 2>/dev/null || true)"
    if [[ "$mode" == *[2367] ]]; then
      echo "Warning: $node is writable by all users; inspect unrelated udev MODE rules." >&2
    fi
  fi
done
[[ "$found" == 1 ]] || echo "Sony hidraw node: not found"

if [[ -x "$venv/bin/python" ]]; then
  "$venv/bin/python" - <<'PY'
import hid
items = hid.enumerate(0x054c, 0x0f86)
print(f"hidapi Sony entries: {len(items)}")
for item in items:
    print(item.get("path"), hex(item.get("usage_page", 0)), hex(item.get("usage", 0)))
PY
else
  echo "Python environment: missing ($venv)"
fi
