#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
is_wsl=false
if [[ -e /proc/sys/fs/binfmt_misc/WSLInterop ]] || grep -qi microsoft /proc/version 2>/dev/null; then
  is_wsl=true
fi

if [[ "$is_wsl" == true && -f "$root/.venv/Scripts/python.exe" ]]; then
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
            path_value="$1"
            shift
            if [[ "$path_value" == */* ]]; then
              path_value="$(wslpath -w "$path_value")"
            fi
            windows_args+=("$path_value")
          fi
          ;;
        --replay=*|--output=*)
          option="${argument%%=*}"
          path_value="${argument#*=}"
          if [[ "$path_value" == */* ]]; then
            path_value="$(wslpath -w "$path_value")"
          fi
          windows_args+=("$option=$path_value")
          ;;
        *) windows_args+=("$argument") ;;
      esac
    done
  else
    windows_args=("$@")
  fi
  exec "$root/.venv/Scripts/python.exe" "$script" "${windows_args[@]}"
fi

if [[ -x "$root/.venv-posix/bin/python" ]]; then
  exec "$root/.venv-posix/bin/python" "$root/imu_live.py" "$@"
fi

case "$(uname -s 2>/dev/null || true)" in
  MINGW*|MSYS*|CYGWIN*)
    if [[ -f "$root/.venv/Scripts/python.exe" ]]; then
      exec "$root/.venv/Scripts/python.exe" "$root/imu_live.py" "$@"
    fi
    ;;
esac

if command -v python3 >/dev/null 2>&1; then
  exec python3 "$root/imu_live.py" "$@"
fi

echo "Python was not found. Run setup.ps1 on Windows or scripts/setup.sh on Linux/macOS." >&2
exit 2
