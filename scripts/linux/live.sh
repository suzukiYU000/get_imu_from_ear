#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
venv="${VIRTUAL_ENV_DIR:-$root/.venv}"

if grep -qi microsoft /proc/version 2>/dev/null; then
  cat >&2 <<'EOF'
This is WSL. A Bluetooth device paired with Windows is normally not exposed as
a Linux hidraw device. Run start-live.ps1 in Windows, or explicitly set
IMU_ALLOW_WSL=1 if the HID device has been passed through to WSL.
EOF
  [[ "${IMU_ALLOW_WSL:-0}" == "1" ]] || exit 2
fi

if [[ ! -x "$venv/bin/python" ]]; then
  echo "Virtual environment not found. Run: bash scripts/linux/setup.sh" >&2
  exit 2
fi

mkdir -p "$root/data/captures"

if command -v flock >/dev/null 2>&1; then
  exec 9>"$root/.imu-live.lock"
  if ! flock -n 9; then
    echo "Another live capture launched from this workspace is already running." >&2
    exit 2
  fi
fi

if [[ "${IMU_SKIP_BLUETOOTH_CONNECT:-0}" != "1" ]]; then
  bash "$root/scripts/linux/ensure-device.sh" || true
fi
cd "$root"

watcher_pid=""
if [[ "${IMU_SKIP_BLUETOOTH_WATCHDOG:-0}" != "1" ]]; then
  bash "$root/scripts/linux/watch-device.sh" &
  watcher_pid=$!
fi
cleanup() {
  if [[ -n "$watcher_pid" ]]; then
    kill "$watcher_pid" 2>/dev/null || true
    wait "$watcher_pid" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

"$venv/bin/python" "$root/imu_live.py" "$@"
