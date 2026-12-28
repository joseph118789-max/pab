#!/usr/bin/env python3
"""
agy_screen_worker.py — inner worker executed INSIDE a screen(1) session.

Runs one AGY task headlessly and writes:
  <output>.raw    raw AGY stdout (JSON envelope)
  <output>.err   diagnostic log
  <output>       parsed AGY response text

Keeps the screen session alive afterwards (interactive bash) so the session
can be reconnected to, captured, and probed.

Usage: agy_screen_worker.py <workspace> <output> <prompt>
"""
import json
import os
import subprocess
import sys
import time

WORKSPACE = sys.argv[1]
OUTPUT = sys.argv[2]
PROMPT = sys.argv[3]

MODEL = os.environ.get("AGY_MODEL", "gemini-3.8-flash-low")
PRINT_TIMEOUT = os.environ.get("AGY_PRINT_TIMEOUT", "300s")
HARD_TIMEOUT = os.environ.get("AGY_TIMEOUT", "420s")

ERR = OUTPUT + ".err"
RAW = OUTPUT + ".raw"


def log(msg: str) -> None:
    with open(ERR, "a", encoding="utf-8") as f:
        f.write(msg + "\n")


log(f"WORKER_START workspace={WORKSPACE} model={MODEL}")

try:
    os.makedirs(os.path.dirname(OUTPUT) or ".", exist_ok=True)
except OSError:
    pass


def _json_complete(path: str) -> bool:
    """True once the AGY JSON envelope is written and parseable."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            payload = json.loads(f.read().strip() or "{}")
        return bool(str(payload.get("status", "")).upper() == "SUCCESS" and payload.get("response"))
    except Exception:  # noqa: BLE001
        return False


def _reap(proc, raw_path: str) -> int:
    """
    AGY 1.5.12 completes the turn but frequently does NOT exit. Watch the
    output file and terminate the child once the envelope is complete, so the
    screen session is freed promptly instead of blocking until the hard
    timeout.
    """
    deadline = time.monotonic() + float(HARD_TIMEOUT.rstrip("s"))
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return proc.returncode
        if _json_complete(raw_path):
            log("WORKER_REAPED_AFTER_OUTPUT")
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
            return proc.returncode if proc.returncode is not None else 124
        time.sleep(1)
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
    return 124


# stdout/stderr go to FILES, never to an unread PIPE (an unread pipe blocks
# the child once the 64 KB buffer fills, which ends in SIGKILL / exit 137).
with open(RAW, "w", encoding="utf-8") as raw_f, open(ERR, "a", encoding="utf-8") as err_f:
    try:
        proc = subprocess.Popen(
            [
                "agy",
                "--dangerously-skip-permissions",
                "--model", MODEL,
                "--output-format", "json",
                "--print-timeout", PRINT_TIMEOUT,
                "--print", PROMPT,
            ],
            cwd=WORKSPACE,
            stdout=raw_f,
            stderr=err_f,
        )
        rc = _reap(proc, RAW)
    except Exception as exc:  # noqa: BLE001
        rc = 125
        log(f"WORKER_SPAWN_ERROR={exc}")

log(f"AGY_EXIT_CODE={rc}")

# Parse the AGY JSON envelope. AGY 1.5.12 frequently does not exit on its own
# after completing a turn, so the exit code is NOT the completion signal —
# the parsed envelope status plus non-empty response is.
status = "UNKNOWN"
response = ""
try:
    with open(RAW, encoding="utf-8", errors="replace") as f:
        payload = json.loads(f.read().strip() or "{}")
    status = str(payload.get("status", "UNKNOWN")).upper()
    response = payload.get("response") or ""
    log(f"AGY_JSON_STATUS={status}")
    log(f"AGY_CONVERSATION_ID={payload.get('conversation_id', '')}")
    log(f"AGY_DURATION_SECONDS={payload.get('duration_seconds', '')}")
    if status != "SUCCESS":
        log(f"AGY_ERROR={payload.get('error', '')}")
except Exception as exc:  # noqa: BLE001
    log(f"JSON_PARSE_ERROR={exc}")

if response:
    with open(OUTPUT, "w", encoding="utf-8") as f:
        f.write(response)
    log(f"RESULT=SUCCESS OUTPUT_BYTES={len(response)}")
else:
    log("RESULT=FAILURE_NO_OUTPUT")

log("TASK_COMPLETE_MARKER")

# Keep the screen session alive for reconnection / capture / injection.
# AGY 1.5.12 frequently does NOT exit after completing a turn (it hangs).
# The hard timeout above bounds this, but we also reap early when the JSON
# envelope is already complete, so the session frees up promptly.
os.execvp("bash", ["bash"])
