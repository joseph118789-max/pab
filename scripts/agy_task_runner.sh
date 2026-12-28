#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# agy_task_runner.sh — reliable headless AGY task executor for PAB/Joseph.
#
# Solves three real defects discovered in AGY CLI 1.5.12:
#   1. `--print` is a BOOLEAN flag. It must be LAST and must carry the prompt.
#      Any flag placed after it is consumed as the prompt.
#   2. Headless mode auto-denies tool calls ("jetski: ... command permission
#      that headless mode cannot prompt for"). --dangerously-skip-permissions
#      is mandatory for real tool execution.
#   3. AGY completes the turn but DOES NOT EXIT (hangs after output).
#      Therefore completion MUST be judged on OUTPUT CONTENT, never on exit code.
#      An unread stdout PIPE also blocks the child (causes SIGKILL/137), so
#      output always goes to FILES.
#
# Usage:
#   agy_task_runner.sh <workspace_dir> <output_file> <prompt>
#
# Env overrides:
#   AGY_MODEL         default gemini-3.8-flash-low
#   AGY_TIMEOUT       hard wall-clock cap for the whole run (default 420s)
#   AGY_PRINT_TIMEOUT AGY internal --print-timeout        (default 300s)
#   AGY_WAIT_GRACE    seconds to wait for a clean exit after output appears
#                     (default 20)
#
# Exit codes:
#   0  output produced and non-empty (SUCCESS, even if AGY had to be reaped)
#   3  AGY produced no output (HARD FAILURE)
#   4  usage error
# ---------------------------------------------------------------------------
set -uo pipefail

WS="${1:-}"
OUT="${2:-}"
PROMPT="${3:-}"

if [[ -z "$WS" || -z "$OUT" || -z "$PROMPT" ]]; then
  echo "usage: $0 <workspace_dir> <output_file> <prompt>" >&2
  exit 4
fi

mkdir -p "$(dirname "$OUT")"
LOG="${OUT}.err"
: >"$OUT"
: >"$LOG"

cd "$WS" || { echo "cannot cd to workspace: $WS" >>"$LOG"; exit 3; }
export PATH="$HOME/.local/bin:$PATH"

MODEL="${AGY_MODEL:-gemini-3.8-flash-low}"
HARD_TIMEOUT="${AGY_TIMEOUT:-420s}"
PRINT_TIMEOUT="${AGY_PRINT_TIMEOUT:-300s}"
GRACE="${AGY_WAIT_GRACE:-20}"

# --- run AGY; stdout/stderr to files (never an unread pipe) ----------------
timeout --kill-after=15s "$HARD_TIMEOUT" \
  agy --dangerously-skip-permissions \
      --model "$MODEL" \
      --output-format json \
      --print-timeout "$PRINT_TIMEOUT" \
      --print "$PROMPT" \
  >"$OUT.raw" 2>"$LOG" &
AGY_PID=$!

# NOTE: --output-format json must come BEFORE --print, because --print is a
# boolean flag that swallows the next argument as its prompt.

# --- watch for output while AGY is running --------------------------------
# AGY 1.5.12 hangs after producing output; detect completion by content.
DEADLINE=$(( $(date +%s) + $(printf '%s' "$HARD_TIMEOUT" | sed 's/s$//') ))
while kill -0 "$AGY_PID" 2>/dev/null; do
  if [[ -s "$OUT.raw" ]]; then
    # Output appeared. Give AGY a short grace period to exit on its own.
    for ((i=0; i<GRACE; i++)); do
      kill -0 "$AGY_PID" 2>/dev/null || break
      sleep 1
    done
    if kill -0 "$AGY_PID" 2>/dev/null; then
      echo "AGY_HUNG_AFTER_OUTPUT=1 (output valid; process reaped)" >>"$LOG"
      kill -TERM "$AGY_PID" 2>/dev/null
      sleep 2
      kill -KILL "$AGY_PID" 2>/dev/null
      wait "$AGY_PID" 2>/dev/null
      AGY_RC=124
    else
      wait "$AGY_PID" 2>/dev/null
      AGY_RC=$?
      echo "AGY_EXIT_CODE=$AGY_RC" >>"$LOG"
    fi
    break
  fi
  if [[ $(date +%s) -ge $DEADLINE ]]; then
    echo "AGY_HARD_TIMEOUT=1" >>"$LOG"
    kill -TERM "$AGY_PID" 2>/dev/null; sleep 2; kill -KILL "$AGY_PID" 2>/dev/null
    wait "$AGY_PID" 2>/dev/null
    break
  fi
  sleep 2
done

# --- parse AGY JSON envelope ---------------------------------------------
# AGY json mode emits: {"conversation_id":..,"status":"SUCCESS|ERROR",
#                       "response":"<text>", "error":.., "duration_seconds":..}
if [[ -s "$OUT.raw" ]]; then
  python3 - "$OUT.raw" "$OUT" <<'PYEOF' 2>>"$LOG"
import json, sys
raw_path, out_path = sys.argv[1], sys.argv[2]
try:
    with open(raw_path, encoding="utf-8", errors="replace") as f:
        payload = json.loads(f.read().strip() or "{}")
except Exception as exc:
    print(f"JSON_PARSE_ERROR={exc}", file=sys.stderr)
    sys.exit(1)
status = str(payload.get("status", "UNKNOWN")).upper()
response = payload.get("response") or ""
with open(out_path, "w", encoding="utf-8") as f:
    f.write(response)
print(f"AGY_JSON_STATUS={status}", file=sys.stderr)
print(f"AGY_CONVERSATION_ID={payload.get('conversation_id','')}", file=sys.stderr)
print(f"AGY_DURATION_SECONDS={payload.get('duration_seconds','')}", file=sys.stderr)
if status != "SUCCESS" or not response.strip():
    print(f"AGY_ERROR={payload.get('error','')}", file=sys.stderr)
    sys.exit(1)
PYEOF
  PARSE_RC=$?
  if [[ $PARSE_RC -eq 0 && -s "$OUT" ]]; then
    echo "RESULT=SUCCESS" >>"$LOG"
    echo "OUTPUT_BYTES=$(wc -c <"$OUT")" >>"$LOG"
    exit 0
  fi
  echo "RESULT=FAILURE_AGY_STATUS" >>"$LOG"
  exit 3
else
  echo "RESULT=FAILURE_NO_OUTPUT" >>"$LOG"
  exit 3
fi
