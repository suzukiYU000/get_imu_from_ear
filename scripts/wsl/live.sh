#!/usr/bin/env bash
# Run Windows Python from a WSL shell so Windows-owned Bluetooth HID is visible.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python="$root/.venv/Scripts/python.exe"
if [[ ! -f "$python" ]]; then
  echo "Windows virtual environment not found. Run setup.ps1 in PowerShell." >&2
  exit 2
fi

script="$root/imu_live.py"
windows_args=()
if command -v wslpath >/dev/null 2>&1; then
  script="$(wslpath -w "$script")"
  while (($#)); do
    argument="$1"
    shift
    case "$argument" in
      --replay|--output)
        windows_args+=("$argument")
        if (($#)); then
          value="$1"
          shift
          [[ "$value" == */* ]] && value="$(wslpath -w "$value")"
          windows_args+=("$value")
        fi
        ;;
      --replay=*|--output=*)
        option="${argument%%=*}"
        value="${argument#*=}"
        [[ "$value" == */* ]] && value="$(wslpath -w "$value")"
        windows_args+=("$option=$value")
        ;;
      *) windows_args+=("$argument") ;;
    esac
  done
else
  windows_args=("$@")
fi
exec "$python" "$script" "${windows_args[@]}"
