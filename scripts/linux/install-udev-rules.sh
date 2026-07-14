#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source_rule="$root/config/udev/70-wf1000xm6-head-tracker.rules"
target_rule="/etc/udev/rules.d/70-wf1000xm6-head-tracker.rules"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Run this installer as root: sudo bash scripts/linux/install-udev-rules.sh" >&2
  exit 2
fi
if ! command -v udevadm >/dev/null 2>&1; then
  echo "udevadm was not found; this installer requires a udev-based Linux system." >&2
  exit 2
fi

install -D -m 0644 "$source_rule" "$target_rule"
udevadm control --reload-rules
udevadm trigger --subsystem-match=hidraw --action=change 2>/dev/null || true
echo "Installed $target_rule"
echo "Reconnect the earbuds, then start the application as your normal user."
if grep -RqsE 'SUBSYSTEM=="hidraw".*MODE="?0?666"?' /etc/udev/rules.d; then
  echo "Warning: another udev rule makes hidraw world-writable; run scripts/linux/diagnose.sh." >&2
fi
