#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python_command="${PYTHON:-python3}"
venv="${VIRTUAL_ENV_DIR:-$root/.venv}"

if ! command -v "$python_command" >/dev/null 2>&1; then
  echo "Python 3 was not found. Install Python 3.10 or newer and python3-venv." >&2
  exit 2
fi

"$python_command" -c 'import sys; raise SystemExit(sys.version_info < (3, 10))' || {
  echo "Python 3.10 or newer is required." >&2
  exit 2
}

if ! "$python_command" -m venv "$venv"; then
  echo "Could not create a virtual environment. On Debian/Ubuntu, install python3-venv." >&2
  exit 2
fi

# PyPI's prebuilt Linux wheel may use HIDAPI's libusb backend, which cannot
# enumerate Bluetooth UHID/hidraw devices. Build the Linux extension from the
# source distribution and explicitly select the hidraw backend instead.
if [[ "$(uname -s)" == "Linux" ]]; then
  if [[ ! -f /usr/include/libudev.h ]] || \
     ! command -v gcc >/dev/null 2>&1 || \
     ! command -v pkg-config >/dev/null 2>&1; then
    echo "Linux build dependencies are missing." >&2
    echo "On Debian/Ubuntu: sudo apt install build-essential python3-dev libudev-dev pkg-config" >&2
    exit 2
  fi
  hid_module="$(
    "$venv/bin/python" - <<'PY' 2>/dev/null || true
import hid
if hid.version_str() == "0.15.0":
    print(hid.__file__)
PY
  )"
  if [[ -n "$hid_module" ]] && ! ldd "$hid_module" 2>/dev/null | grep -q libusb; then
    echo "Requirement already satisfied: hidapi==0.15.0 (Linux hidraw backend)"
  else
    env -u HIDAPI_WITH_LIBUSB HIDAPI_WITH_HIDRAW=1 "$venv/bin/python" -m pip install \
      --disable-pip-version-check --no-cache-dir --no-binary=hidapi --force-reinstall \
      -r "$root/requirements.txt"
  fi
else
  "$venv/bin/python" -m pip install \
    --disable-pip-version-check -r "$root/requirements.txt"
fi
mkdir -p "$root/data/captures"

echo "Setup complete: $venv"
echo "Next: bash scripts/linux/live.sh"
echo "If HID access is denied: sudo bash scripts/linux/install-udev-rules.sh"
