#!/usr/bin/env bash
# Compatibility entry point. Linux-specific commands live together below.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if grep -qi microsoft /proc/version 2>/dev/null && \
   [[ -f "$root/.venv/Scripts/python.exe" ]]; then
  exec bash "$root/scripts/wsl/live.sh" "$@"
fi
exec bash "$root/scripts/linux/live.sh" "$@"
