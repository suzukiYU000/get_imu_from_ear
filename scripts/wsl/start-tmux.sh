#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
session="${1:-wf1000xm6-live}"
http_port="${IMU_HTTP_PORT:-8876}"

[[ "$session" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "Invalid tmux session name." >&2; exit 2; }
[[ "$http_port" =~ ^[0-9]+$ ]] && ((http_port >= 1 && http_port <= 65535)) || {
  echo "IMU_HTTP_PORT must be between 1 and 65535." >&2; exit 2;
}
command -v tmux >/dev/null 2>&1 || { echo "tmux is not installed in WSL." >&2; exit 2; }
[[ -f "$root/.venv/Scripts/python.exe" ]] || {
  echo "Run setup.ps1 in PowerShell before starting the WSL tmux wrapper." >&2; exit 2;
}

if tmux has-session -t "$session" 2>/dev/null; then
  echo "tmux session '$session' is already running."
else
  printf -v live_command '%q ' bash "$root/scripts/wsl/live.sh" --http-port "$http_port" --no-browser
  tmux new-session -d -s "$session" -n live "$live_command"
  tmux set-option -t "$session" @get_imu_from_ear_root "$root"
  echo "Started WSL tmux session '$session' using Windows Python."
fi
echo "Dashboard: http://127.0.0.1:$http_port/"
echo "Attach: tmux attach -t $session"
