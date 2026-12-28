#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# agy_screen_runner.sh — screen(1)-managed long-running AGY task executor.
#
# Use this when a task must run in a PERSISTENT terminal session that can be
# monitored, reconnected to, and captured while it is still executing.
#
# Why screen and not tmux: tmux is not installed on this host. GNU Screen
# 4.09.01 is present and sufficient.
#
# ⚠️ HOST CONSTRAINT (measured 2026-11-21): screen sessions created from an
# OpenClaw `exec` call are killed when that exec's process group is torn down.
# `setsid`/`nohup` do NOT help — the runner reaps the whole descendant tree.
# Therefore `start` MUST be invoked from a long-lived exec session that stays
# alive for the duration of the task (use `exec background=true`, or run
# start+monitor+collect inside ONE exec invocation).
#
# Usage:
#   agy_screen_runner.sh start   <session> <workspace> <output> <prompt>
#   agy_screen_runner.sh status  <session>
#   agy_screen_runner.sh capture <session> <dest_file>
#   agy_screen_runner.sh send    <session> <command>
#   agy_screen_runner.sh kill    <session>
#
# Exit codes: 0 ok | 3 failure | 4 usage error
# ---------------------------------------------------------------------------
set -uo pipefail

export PATH="$HOME/.local/bin:$PATH"

MODEL="${AGY_MODEL:-gemini-3.8-flash-low}"
PRINT_TIMEOUT="${AGY_PRINT_TIMEOUT:-300s}"
HARD_TIMEOUT="${AGY_TIMEOUT:-420s}"

die() { echo "$*" >&2; exit 4; }
usage() { die "usage: $0 {start|status|capture|send|kill} ..."; }

# --- inner worker: executed INSIDE the screen session -----------------------
# Written to a standalone file to avoid nested-quoting fragility.
_screen_worker() {
  local ws="$1" out="$2" prompt="$3"
  local err_log="${out}.err" raw="${out}.raw"

  cd "$ws" || { echo "WORKER_CD_FAILED" >>"$err_log"; exec bash; }

  timeout --kill-after=15s "$HARD_TIMEOUT" \
    agy --dangerously-skip-permissions \
        --model "$MODEL" \
        --output-format json \
        --print-timeout "$PRINT_TIMEOUT" \
        --print "$prompt" \
    >"$raw" 2>"$err_log"
  echo "AGY_EXIT_CODE=$?" >>"$err_log"

  python3 - "$raw" "$out" >>"$err_log" 2>&1 <<'PYEOF'
import json, sys
raw_path, out_path = sys.argv[1], sys.argv[2]
try:
    with open(raw_path, encoding="utf-8", errors="replace") as f:
        payload = json.loads(f.read().strip() or "{}")
except Exception as exc:
    print(f"JSON_PARSE_ERROR={exc}")
    sys.exit(1)
status = str(payload.get("status", "UNKNOWN")).upper()
response = payload.get("response") or ""
with open(out_path, "w", encoding="utf-8") as f:
    f.write(response)
print(f"AGY_JSON_STATUS={status}")
print(f"AGY_CONVERSATION_ID={payload.get('conversation_id','')}")
print(f"AGY_DURATION_SECONDS={payload.get('duration_seconds','')}")
if status != "SUCCESS" or not response.strip():
    print(f"AGY_ERROR={payload.get('error','')}")
    sys.exit(1)
PYEOF
  echo "TASK_COMPLETE_MARKER" >>"$err_log"
  # Keep the session alive so it can be reconnected to / captured.
  exec bash
}

cmd_start() {
  local session="${1:-}" ws="${2:-}" out="${3:-}" prompt="${4:-}"
  [[ -n "$session" && -n "$ws" && -n "$out" && -n "$prompt" ]] \
    || die "usage: $0 start <session> <workspace> <output_file> <prompt>"
  command -v screen >/dev/null || die "screen not installed"
  [[ -d "$ws" ]] || die "workspace not found: $ws"
  mkdir -p "$(dirname "$out")" || die "cannot create output dir"

  # The worker is a standalone Python script — no nested shell quoting.
  local worker="$(dirname "$(readlink -f "$0")")/agy_screen_worker.py"
  [[ -f "$worker" ]] || die "worker script not found: $worker"

  # 'screen -dmS <name> python3 <worker> ...' keeps a persistent shell: the
  # worker ends with exec bash, so the session stays alive after the task
  # completes and can be captured / reconnected / probed.
  screen -dmS "$session" python3 "$worker" "$ws" "$out" "$prompt"
  sleep 2

  if screen -ls 2>/dev/null | grep -q "[.]${session}[[:space:]]"; then
    echo "SESSION_STARTED=$session"
    echo "OUTPUT=$out"
    echo "LOG=${out}.err"
    echo "WORKER=$worker"
    return 0
  fi
  echo "SESSION_FAILED_TO_START=$session" >&2
  return 3
}

cmd_status() {
  local session="${1:-}" ; [[ -n "$session" ]] || die "usage: $0 status <session>"
  if screen -ls 2>/dev/null | grep -q "[.]${session}[[:space:]]"; then
    echo "SESSION_RUNNING=$session"
    return 0
  fi
  echo "SESSION_NOT_RUNNING=$session"
  return 3
}

cmd_capture() {
  local session="${1:-}" dest="${2:-}"
  [[ -n "$session" && -n "$dest" ]] || die "usage: $0 capture <session> <dest_file>"
  screen -S "$session" -X hardcopy -h "$dest" >/dev/null 2>&1 || {
    echo "CAPTURE_FAILED=$session" >&2; return 3; }
  echo "CAPTURED=$dest"
  return 0
}

cmd_send() {
  local session="${1:-}" command="${2:-}"
  [[ -n "$session" && -n "$command" ]] || die "usage: $0 send <session> <command>"
  # Leading newline guarantees a clean prompt before injecting.
  screen -S "$session" -X stuff $'\n' >/dev/null 2>&1
  screen -S "$session" -X stuff "${command}"$'\n' >/dev/null 2>&1 || {
    echo "SEND_FAILED=$session" >&2; return 3; }
  echo "SENT_TO=$session"
  return 0
}

cmd_kill() {
  local session="${1:-}" ; [[ -n "$session" ]] || die "usage: $0 kill <session>"
  screen -S "$session" -X quit >/dev/null 2>&1
  echo "KILLED=$session"
  return 0
}

case "${1:-}" in
  start)   shift; cmd_start   "$@" ;;
  status)  shift; cmd_status  "$@" ;;
  capture) shift; cmd_capture "$@" ;;
  send)    shift; cmd_send    "$@" ;;
  kill)    shift; cmd_kill    "$@" ;;
  *) usage ;;
esac
