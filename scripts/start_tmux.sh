#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
session="${1:-wf1000xm6-live}"
http_port="${IMU_HTTP_PORT:-8876}"

if [[ ! "$session" =~ ^[A-Za-z0-9_.-]+$ ]]; then
  echo "Session name may contain only letters, digits, dot, underscore, and hyphen." >&2
  exit 2
fi
if [[ ! "$http_port" =~ ^[0-9]+$ ]] || ((http_port < 1 || http_port > 65535)); then
  echo "IMU_HTTP_PORT must be an integer from 1 through 65535." >&2
  exit 2
fi
if ! command -v tmux >/dev/null 2>&1; then
  echo "tmux is not installed. It is optional; run scripts/live.sh directly instead." >&2
  exit 2
fi

session_exists() {
  tmux list-sessions -F '#{session_name}' 2>/dev/null | grep -Fqx "$session"
}

while IFS= read -r existing_session; do
  [[ "$existing_session" == "$session" ]] && continue
  existing_root="$(tmux show-option -qv -t "$existing_session" @get_imu_from_ear_root 2>/dev/null || true)"
  if [[ "$existing_root" == "$root" ]]; then
    echo "This project is already managed by tmux session '$existing_session'." >&2
    exit 2
  fi
done < <(tmux list-sessions -F '#{session_name}' 2>/dev/null || true)

if ! session_exists; then
  tmux new-session -d -s "$session" -n live bash
else
  owner="$(tmux show-option -qv -t "$session" @get_imu_from_ear_root 2>/dev/null || true)"
  if [[ -n "$owner" && "$owner" != "$root" ]]; then
    echo "tmux session '$session' belongs to another project: $owner" >&2
    exit 2
  fi
  if ! tmux list-windows -t "$session" -F '#{window_name}' | grep -Fqx live; then
    tmux new-window -d -t "$session" -n live bash
  fi
fi
tmux set-option -t "$session" @get_imu_from_ear_root "$root"
tmux set-option -t "$session" @get_imu_from_ear_mode "direct-hidapi"

current="$(tmux display-message -p -t "$session:live" '#{pane_current_command}')"
stored_port="$(tmux show-option -qv -t "$session" @get_imu_from_ear_http_port 2>/dev/null || true)"
case "$current" in
  bash|dash|sh|zsh)
    tmux set-option -t "$session" @get_imu_from_ear_http_port "$http_port"
    args=(--http-port "$http_port")
    if [[ "${IMU_NO_BROWSER:-0}" == "1" ]]; then
      args+=(--no-browser)
    fi
    printf -v command '%q ' bash "$root/scripts/live.sh" "${args[@]}"
    tmux send-keys -t "$session:live" "$command" C-m
    echo "Started direct HID capture in $session:live."
    ;;
  *)
    if [[ -z "$stored_port" ]]; then
      echo "The running pane has no recorded dashboard port. Stop it once, then rerun this script." >&2
      exit 2
    fi
    if [[ "$stored_port" != "$http_port" ]]; then
      echo "Requested port $http_port differs from the running dashboard on $stored_port." >&2
      echo "Stop the live pane before changing IMU_HTTP_PORT." >&2
      exit 2
    fi
    http_port="$stored_port"
    echo "$session:live is already running ($current)."
    ;;
esac

tmux select-window -t "$session:live"
distribution="${WSL_DISTRO_NAME:-<distribution>}"
echo "Dashboard: http://127.0.0.1:$http_port/"
echo "Attach from PowerShell: wsl -d $distribution -- tmux attach -t $session"
echo "Attach inside WSL: tmux attach -t $session"
echo "Detach with Ctrl-b d; stop with Ctrl-c."
