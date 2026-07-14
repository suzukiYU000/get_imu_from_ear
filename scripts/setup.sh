#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
python_command="${PYTHON:-python3}"
venv="${VIRTUAL_ENV_DIR:-$root/.venv-posix}"

"$python_command" -m venv "$venv"
"$venv/bin/python" -m pip install \
  --disable-pip-version-check -r "$root/requirements.txt"

echo "Ready. Start with: bash scripts/live.sh"
