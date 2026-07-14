#!/usr/bin/env bash
# Compatibility entry point. Linux-specific commands live together below.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec bash "$root/scripts/linux/setup.sh" "$@"
