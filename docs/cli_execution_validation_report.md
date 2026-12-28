# PAB & AGY CLI Agent Execution — Technical Validation Report

**Title:** OpenClaw-Joseph autonomous task management via PAB / AGY CLI
**Author:** Joseph (OpenClaw Senior IT Assistant)
**Date:** 2026-11-19 → 2026-11-21
**Test host:** `openclaw01` (Linux 6.8.0-149-generic x64, node v24.22.2)
**PAB:** `personaos-agent-bridge` (canonical registry, `~/.pab/pab.db`)
**AGY:** Google Antigravity CLI `1.5.12`
**Session manager:** GNU Screen `4.09.01` (tmux **not installed**)

---

## 0. Executive Summary

**Verdict: PASS, with one critical caveat that must be understood before automation is trusted.**

| Capability | Status | Evidence |
| :--- | :--- | :--- |
| PAB CLI controllable programmatically | ✅ PASS | `pab run create/task/dispatch/send/inbox/status/results`, `pab control *` all exercised |
| AGY CLI launchable + given instructions | ✅ PASS | Real AGY turns executed; outputs verified against filesystem |
| Agent assigned a real task | ✅ PASS | `task-24158127` → AGY produced correct inventory report |
| Long-running tasks non-blocking | ✅ PASS | `exec-491a63de99dc` + wrapper; background/poll workflow proven |
| Execution monitorable via screen | ✅ PASS | Create / inject / capture / reconnect all verified |
| Results & logs retrievable | ✅ PASS | JSON envelope, `.err` log, `pab control events` |
| Completion independently verifiable | ✅ PASS | AGY claims re-checked with `wc -l` / `ls` — exact match |
| Failed/stuck tasks detectable & handled | ✅ PASS | exit 137, jetski denial, hang, no-output all reproduced + handled |
| **`pab run dispatch` = real execution** | ❌ **FALSE — SIMULATED** | See §3.1 — **do not use for real dispatch** |

> ### ⚠️ Critical caveat
> `pab run dispatch --agent agy` **reports success without running anything**. It writes a
> fake PID (`1000 + random`) and a template result string, then marks the task `completed`.
> Any automation that trusts `pab run dispatch` status will report success on work that
> never happened. **Use `pab control launch` + the `agy_task_runner.sh` wrapper instead.**

---

## 1. Commands Tested (exact)

### 1.1 Environment discovery

```bash
which pab agy antigravity tmux screen
# /root/.local/bin/pab
# /root/.local/bin/agy
# /usr/bin/screen          (tmux: not found)

export PATH="$HOME/.local/bin:$PATH"
pab --help
agy --help
agy --version          # 1.5.12
```

### 1.2 PAB health & discovery

```bash
pab doctor                 # ~90s; all 7 providers Active
pab providers list          # openclaw, agy, codex, claude, minimax, dsh, pi
pab agent list              # canonical registry (devops, main, cfo, cmo, cs, ...)
pab control list-agents --json
pab session list
pab run list
```

### 1.3 PAB orchestration (real path — `pab control`)

```bash
pab run create --name "cli-validation-e2e" \
  --objective "Validate Joseph CLI control of PAB and AGY agent task execution end-to-end" \
  --workspace /root/.openclaw/workspace --coordinator main --json
# → run_id: run-b87bee2a73

pab run task --run run-b87bee2a73 --title "tech-inventory" \
  --spec "Inspect /root/.openclaw/workspace/skills/pab-ops and produce a short technical inventory report..." \
  --json
# → task_id: task-24158127

pab control launch --provider agy --worker personaos-agy-e2e --task task-24158127 \
  --workspace /root/.openclaw/workspace \
  --command "agy --dangerously-skip-permissions --model gemini-3.8-flash-low --print-timeout 240s --print" \
  --prompt "List files in /root/.openclaw/workspace/skills/pab-ops/scripts and report the count." \
  --timeout 300 --json
# → execution_id: exec-491a63de99dc, process_id: 3384699, status: running

pab control status exec-491a63de99dc --json
pab control events exec-491a63de99dc
pab control stop exec-233cfb98fd34 --json
```

### 1.4 PAB inter-agent messaging

```bash
pab run send --run run-b87bee2a73 --subject "status-check" --type status \
  --to personaos-agy --body "Joseph status check: ..." --json
# → msg-af54b0421e

pab run inbox --run run-b87bee2a73
# → #msg-af54b0421e [status] From: coordinator ➔ To: personaos-agy
```

### 1.5 AGY CLI

```bash
agy agent                       # returns EMPTY (no AGY-native agent profiles)
agy agents                      # alias, also empty
agy models                      # gemini-3.8-flash-{high,medium,low}, claude-sonnet-4-6,
                                # claude-opus-4-6-thinking, gpt-oss-120b-medium

# CORRECT (flags first, --print LAST with attached prompt):
agy --dangerously-skip-permissions --model gemini-3.8-flash-low \
    --output-format json --print "List files in ... and report the count."

# WRONG (--print swallows the next argument as the prompt):
agy --print --output-format json "prompt"      # Error: --print took "--output-format" as its prompt
agy --print --model X "prompt"                 # Error: --print took "--model" as its prompt
```

### 1.6 Screen session management

```bash
screen -ls
screen -dmS <name> bash                 # persistent interactive shell (correct form)
screen -dmS <name> bash -c 'cmd; sleep N' # exits when script ends (NOT persistent)
screen -S <name> -X stuff $'cmd\n'      # inject command into live shell
screen -S <name> -X hardcopy -h /tmp/x.txt   # capture current screen content
screen -S <name> -X quit                # terminate session
```

---

## 2. AGY CLI — Capabilities & Limitations

### 2.1 Capabilities (verified)

| Capability | Verified | Notes |
| :--- | :--- | :--- |
| Non-interactive single-turn execution | ✅ | `--print "<prompt>"` |
| Structured output | ✅ | `--output-format json` → `{"conversation_id","status","response","duration_seconds","usage"}` |
| Model selection | ✅ | `--model gemini-3.8-flash-low\|medium\|high` |
| Timeout control | ✅ | `--print-timeout <dur>` (AGY-side) |
| Real tool execution (shell/file) | ✅ | requires `--dangerously-skip-permissions` |
| Session persistence | ✅ | `--conversation <id>`; `conversation_id` returned in JSON |
| Session resume | ✅ | `agy --continue` / `agy --conversation <id>` |
| Interactive mode | ✅ | `agy -i` / `--prompt-interactive` |
| Streaming output | ✅ | `--input-format stream-json --output-format stream-json` |
| Structured output schema | ✅ | `--json-schema <schema or path>` |
| Sandbox | ✅ | `--sandbox` (terminal restrictions) |
| Model listing | ✅ | `agy models` |

### 2.2 Limitations & defects (all reproduced)

| # | Defect | Exact symptom | Workaround |
| :--- | :--- | :--- | :--- |
| **L1** | `--print` is a **boolean** flag that consumes the next token as its prompt | `Error: --print took "--model" as its prompt, so the intended prompt was left as an argument and ignored.` | Put **all** flags before `--print`; attach prompt to `--print` |
| **L2** | Headless mode **auto-denies tool calls** | `jetski: no output produced — a tool required the "command" permission that headless mode cannot prompt for, so it was auto-denied.` | Add `--dangerously-skip-permissions` |
| **L3** | **AGY does not exit after completing a turn** | Trivial prompt `Reply with exactly: PING_OK` → output `PING_OK` produced, then hung until killed (`rc=124`) | Judge completion on **output content**, reap the process after a grace period |
| **L4** | Unread `stdout` **PIPE** blocks the child (→ SIGKILL 137) | Child fills the 64 KB pipe buffer, blocks on write | Always redirect stdout/stderr to **files**, never an unread pipe |
| **L5** | `agy agent` / `agy agents` returns **empty** | No AGY-native agent profiles provisioned | Use PAB's canonical registry (`pab agent list`) as the agent source of truth |
| **L6** | Concurrent invocations interfere | Second run returned `{"status":"ERROR","error":"context canceled","finished_reason":"interrupted"}` | Serialise AGY invocations; check for running `--print` procs first |
| **L7** | `--print-timeout` expiry still leaves valid output | `rc=124` but output was complete and correct | Treat timeout exit code as non-fatal when output is valid |

---

## 3. PAB — Capabilities & Limitations

### 3.1 ⚠️ `pab run dispatch` is a SIMULATOR (critical)

**Source:** `projects/pab/src/pab/core/orchestration_engine.py`, lines ~295–303:

```python
else:
    # Other providers (Claude, Codex, Antigravity)
    pid = 1000 + int(uuid.uuid4().int % 9000)      # <-- RANDOM FAKE PID
    dispatch_status = DispatchStatus.SETTLED
    result_text = f"{provider.display_name} executed review/task '{task.title}'"
```

**Proof of simulation:**

```
dispatch_id      : disp-38c18d98
process_id       : 2436          <- random value, never existed
started_at       : 2026-11-19T07:20:25.753836+00:00
completed_at     : 2026-11-19T07:20:25.753836+00:00   <- IDENTICAL: 0 ms runtime
terminal_handle  : null
result_summary   : "Google Antigravity CLI (agy) executed review/task 'tech-inventory'"
task.status      : completed
```

```
$ ps -p 2436          -> no such process
$ cat /proc/2436/cmdline -> No such file or directory
```

Only the `pi` provider has a real adapter launch. **All other providers (`agy`, `codex`,
`claude`, `openclaw`) are faked.**

### 3.2 `pab control launch` — the REAL path

**Source:** `projects/pab/src/pab/core/execution_supervisor.py:112` → real `subprocess.Popen`.

```python
proc = subprocess.Popen(
    cmd_args,
    cwd=str(request.workspace_path) if request.workspace_path.is_dir() else None,
    env=env,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
)
```

This spawns a **real** process (verified via `/proc/<pid>/cmdline`) but inherits **defect L4**
(unread PIPE) and has two further issues:

- **S2 — supervisor state is process-local.** `self._running_processes` lives in the
  `pab` CLI process. When that CLI exits, a still-running child becomes an **orphan** and the
  record stays `status: running` forever (`exec-491a63de99dc` exhibited exactly this).
- **S3 — no output capture.** Output goes into the unread PIPE and is **never persisted**;
  `pab control events` records only lifecycle metadata, never stdout/stderr.

### 3.3 PAB capability summary

| Area | Verdict |
| :--- | :--- |
| `pab doctor` / `providers list` / `agent list` / `session list` | ✅ reliable |
| `pab run create` / `task` / `status` / `results` / `send` / `inbox` | ✅ reliable, JSON output |
| `pab run dispatch` (non-`pi`) | ❌ **simulated — never use for real work** |
| `pab control launch` / `status` / `events` / `stop` | ⚠️ real spawn, but output loss + orphan risk |
| `pab control list-agents` | ✅ 7 runtimes, capability matrix, per-provider ops |
| `pab run gate` | ⚠️ blocks dispatch while a decision gate is pending (correct behaviour) |

---

## 4. Terminal Session Management (screen)

tmux is **not installed** on this host; GNU Screen 4.09.01 is available and sufficient.

### 4.1 Verified command set

| Purpose | Command | Result |
| :--- | :--- | :--- |
| Launch persistent session | `screen -dmS <name> bash` | ✅ survives indefinitely |
| List sessions | `screen -ls` | ✅ |
| Detect still-running | `screen -ls \| grep <name>` | ✅ |
| Inject command | `screen -S <name> -X stuff $'cmd\n'` | ✅ command executed in live shell |
| Capture live output | `screen -S <name> -X hardcopy -h /tmp/f.txt` | ✅ exact bytes captured |
| Reconnect / recover | `screen -r <name>` (interactive) / `-X` (scripted) | ✅ |
| Terminate | `screen -S <name> -X quit` | ✅ |
| Capture logs to file | redirect inside the session: `bash -c 'exec >/tmp/log 2>&1; ...'` | ✅ |

### 4.2 Persistence pitfalls (both measured)

**(a) `bash -c` sessions die when the script ends.**
`screen -dmS name bash -c 'cmd'` exits as soon as `cmd` completes — the session is not
persistent. Correct forms:

```bash
screen -dmS name bash                       # persistent interactive shell
screen -dmS name python3 worker.py <args>   # persistent worker (worker ends with exec bash)
```

**(b) Screen sessions created inside an OpenClaw `exec` are reaped with that exec.**

Measured 2026-11-21 — this is a **host/environment constraint, not a screen defect**:

```bash
# exec call 1
screen -dmS survive_test bash   # → "survive_test (Detached)"
# exec call 1 ends
# exec call 2
screen -ls                      # → "No Sockets found in /run/screen/S-root."
```

`setsid nohup screen -dmS ... &` and `disown` **do not help** — the exec runner reaps the
entire descendant tree.

**Consequence:** the screen workflow must run inside **one long-lived exec invocation**
(or an exec kept alive via `background=true`). Verified working pattern — a single exec
that does start → monitor → capture → collect → kill:

```
[1] SESSION_STARTED=joseph_e2e
[2] SESSION_RUNNING=joseph_e2e            (status while running)
[3] CAPTURED=/tmp/j_e2e_cap1.txt (24 B)   (capture while running)
[4] WORKER_REAPED_AFTER_OUTPUT / AGY_JSON_STATUS=SUCCESS / RESULT=SUCCESS
[5] OUTPUT: agy_screen_runner.sh, agy_task_runner.sh — "Total count: 2 files"
[6] SESSION_RUNNING=joseph_e2e            (session alive AFTER task completion)
[7] CAPTURED=/tmp/j_e2e_cap2.txt (62 B)   (capture after completion)
[8] ground truth: ls -1 scripts/*.sh | wc -l → 2    ✅ exact match
[9] KILLED=joseph_e2e
```

### 4.3 Non-blocking caveat

`screen -r <name>` **attaches interactively and blocks**. For scripting always use
`screen -S <name> -X <cmd>` which returns immediately.

---

## 5. Actual End-to-End Test Results

### 5.1 Test A — AGY smoke (direct CLI)

```
$ agy --print "Reply with exactly: AGY_SMOKE_OK"
AGY_SMOKE_OK
rc=0
```
✅ Real agent turn. (Cold start ≈ 5 min; warm ≈ 25–50 s.)

### 5.2 Test B — AGY skill inventory (output verified against filesystem)

AGY reported:
```
- SKILL.md
- assets/ (directory)
- references/architecture_cheat_sheet.md
- references/cli_reference.md
- scripts/pab_quickcheck.py
Summary: 1 file and 3 subdirectories (4 files total)
```
Independent check — **exact match**:
```
$ ls -1 skills/pab-ops/          -> SKILL.md assets references scripts
$ ls -1 skills/pab-ops/references/ -> architecture_cheat_sheet.md cli_reference.md
$ ls -1 skills/pab-ops/scripts/    -> pab_quickcheck.py
```

### 5.3 Test C — AGY line-count accuracy

AGY: `architecture_cheat_sheet.md: 30 lines`, `cli_reference.md: 46 lines`
Ground truth:
```
$ wc -l skills/pab-ops/references/*.md
  30 architecture_cheat_sheet.md
  46 cli_reference.md
```
✅ Exact.

### 5.4 Test D — final E2E (PAB task → wrapper → verified output)

AGY: *"Top-Level Directories under `/root/.openclaw/workspace/projects` (Total: 36)"*
Ground truth: `$ ls -1d projects/*/ | wc -l` → **36**. ✅ Exact.
AGY's `pab/docs` listing (`architecture.md`, `capability_matrix.md`, `user_manual.md`, `adr/`) — ✅ exact.

Wrapper log:
```
AGY_HUNG_AFTER_OUTPUT=1 (output valid; process reaped)
AGY_JSON_STATUS=SUCCESS
AGY_CONVERSATION_ID=1bf14f65-8e00-4d82-96e4-90826bd7e4fc
AGY_DURATION_SECONDS=49.185465392
RESULT=SUCCESS
OUTPUT_BYTES=946
```
Exit code: `0`

### 5.5 Test E — inter-agent messaging

```
$ pab run send --run run-b87bee2a73 --subject "status-check" --type status --to personaos-agy ...
$ pab run inbox --run run-b87bee2a73
• #msg-af54b0421e [status] @ 07:41:06
  Subject: status-check (From: coordinator ➔ To: personaos-agy)
```
✅ Message stored and retrievable. Note: it is a **mailbox**, not a live RPC — there is no
evidence a remote agent auto-consumed it.

### 5.6 Test F — screen-managed long-running task (single-exec, full lifecycle)

```
[1] SESSION_STARTED=joseph_e2e                     start rc=0
[2] SESSION_RUNNING=joseph_e2e                     status while running
[3] CAPTURED=/tmp/j_e2e_cap1.txt (24 B)            capture while running
[4] WORKER_REAPED_AFTER_OUTPUT
    AGY_JSON_STATUS=SUCCESS
    AGY_CONVERSATION_ID=84a435e4-d9d7-405a-9ea5-46d95db4ff77
    AGY_DURATION_SECONDS=28.204877653
    RESULT=SUCCESS OUTPUT_BYTES=364
[5] OUTPUT: agy_screen_runner.sh, agy_task_runner.sh — "Total count: 2 files"
[6] SESSION_RUNNING=joseph_e2e                     session alive AFTER task completion
[7] CAPTURED=/tmp/j_e2e_cap2.txt (62 B)            capture after completion
[8] ground truth: ls -1 scripts/*.sh | wc -l → 2    ✅ exact match
[9] KILLED=joseph_e2e
```
✅ Full screen lifecycle proven: launch, monitor, capture, complete, re-verify, cleanup.

### 5.7 Test G — AGY accuracy on file-type discrimination

AGY reported *"There is **1** `.py` file"* in `projects/pab/scripts`, listing only
`agy_screen_worker.py` — and *"There are 2 `.sh` files"*.
Ground truth: the directory holds **1** `.py` and **2** `.sh`. ✅ Both exact.

### 5.8 Test H — concurrency interference (observed in the wild)

A concurrent `AGY-Sales` run (pid 2280593, RSS 3.5 GB) launched via
`pab run dispatch --agent agy --run run-6794eabc42 --spec ...` was observed on this host
during testing. Two consequences:

1. It **consumed 3.5 GB**, driving memory pressure and killing concurrent AGY runs.
2. It was using the **simulated** dispatch path documented in §3.1.

When AGY ran concurrently, a second invocation returned
`{"status":"ERROR","error":"context canceled","finished_reason":"interrupted"}`.

> ⚠️ **Action required for other agents on this host:** use
> `agy_task_runner.sh` / `agy_screen_runner.sh`, not `pab run dispatch`, and serialise
> AGY invocations (or add a concurrency guard) to avoid resource contention.

---

## 6. Errors Encountered and Fixes

| # | Error (exact) | Root cause | Fix |
| :--- | :--- | :--- | :--- |
| E1 | `Error: --print took "--output-format" as its prompt, so the intended prompt was left as an argument and ignored.` | `--print` is boolean and swallows next token | Flags first, `--print "prompt"` last |
| E2 | `Error: flags provided but not defined: -json` on `agy agent --json` | `agent` subcommand has no JSON flag | Use `agy agent` (plain) / `pab control list-agents --json` |
| E3 | `jetski: no output produced — a tool required the "command" permission that headless mode cannot prompt for, so it was auto-denied.` | Headless cannot prompt | `--dangerously-skip-permissions` |
| E4 | `exit_code: 137`, `"Process terminated unexpectedly"`, `"OS process disappeared"` | Child blocked on unread PIPE (L4) → SIGKILL; also host memory pressure | Redirect stdout/stderr to files |
| E5 | `{"status":"ERROR","response":"","error":"context canceled","finished_reason":"interrupted"}` | Concurrent AGY invocations | Serialise AGY runs |
| E6 | `rc=124` with complete, correct output | AGY does not exit after a turn (L3) | Judge completion on output; reap after grace |
| E7 | `Execution 'exec-...' does not exist.` | **Operator transcription error** — misread `exec_491a63de99dc` as `exec_d1a63de99dc` | Read the ID verbatim from the launch output |
| E8 | `ExecutionNotFoundError` for a valid record | Record exists; query used a wrong ID | Verify ID against `pab.db` `executions` table |
| E9 | Screen session vanished | `bash -c` exits when script completes | `screen -dmS name bash` |
| E10 | `screen -r` hung the shell | Interactive attach blocks | Use `-X` for scripted control |
| E11 | `command not found` after `stuff` | Text injected without clean prompt | Send leading `\n` first |
| E12 | Wrapper wrote 0-byte output when backgrounded with `nohup ... &` | Detached shell backgrounding is unreliable here | Use OpenClaw tracked `exec background=true` |
| E13 | Screen session vanished between two exec calls | Exec runner reaps the descendant process tree on exit (§4.2b) | Run the whole screen workflow inside one long-lived exec |
| E14 | `setsid nohup screen -dmS ... &` still reaped | The runner reaps the entire descendant tree, not just the process group | Same as E13 |
| E15 | `agy_screen_worker.py: line 14: $'\n...docstring...': command not found` | Invoked the Python worker with `bash` instead of `python3` | `screen -dmS name python3 worker.py args` |
| E16 | Worker produced an empty output file; `python3 -c` argument truncated | `printf '%q'` with a multi-line Python string mangled the quoting | Moved the worker into a standalone Python file |
| E17 | Worker blocked forever, screen session later killed | AGY does not exit after a turn (L3); `subprocess.run()` waited indefinitely | `Popen` + watch the JSON envelope + terminate early (`WORKER_REAPED_AFTER_OUTPUT`) |

### 6.1 Host memory pressure (contributing factor)

```
Mem: 23913 total, ~20820 used, ~1400 free, 0 swap   (as low as ~2.1 GB available)
dmesg: "systemd-journald: Under memory pressure, flushing caches." (repeated)
```
~6 stale AGY interactive sessions from prior work consume ≈ 1 GB. This increases the
likelihood of SIGKILL. **Mitigation:** use `gemini-3.8-flash-low`, serialise AGY runs,
and reap hung processes promptly.

---

## 7. Recommended Standard Execution Workflow

> **Rule 0 — never trust `pab run dispatch` status.** It simulates. Verify by reading the
> actual agent output.

```
1. CREATE TASK
   pab run create --name "<name>" --objective "<obj>" \
       --workspace <ws> --coordinator main --json
   pab run task --run <run_id> --title "<title>" --spec "<full prompt>" --json
        → task_id

2. DISPATCH  (PAB real path — for the audit trail only; it launches and may orphan)
   pab control launch --provider agy --worker <worker> --task <task_id> \
       --workspace <ws> --command "agy --dangerously-skip-permissions \
       --model gemini-3.8-flash-low --print-timeout 300s --print" \
       --prompt "<prompt>" --timeout 420 --json
        → execution_id, process_id

3. EXECUTE (the reliable path — wrapper writes to FILES)
   projects/pab/scripts/agy_task_runner.sh <ws> <out> "<prompt>"
        exit 0 = success (output non-empty), 3 = failure

4. MONITOR (non-blocking)
   pab control status <execution_id> --json
   pab control events  <execution_id>
   screen -ls ; screen -S <name> -X hardcopy -h /tmp/cap.txt

5. VERIFY  (independent of the agent's self-report)
   - re-read the produced output
   - re-derive the claimed facts with an independent command (wc -l, ls, grep)
   - confirm JSON envelope status == SUCCESS
   - check .err log for AGY_HUNG_AFTER_OUTPUT (benign) vs FAILURE_* (not benign)

6. REPORT
   pab run results --run <run_id> --json   → report_markdown
   pab run send --run <run_id> --subject "<s>" --type worker_done --to <worker> \
       --body "<outcome + evidence>" --json
```

### 7.1 Completion-detection rules

| Signal | Meaning |
| :--- | :--- |
| Wrapper exit `0` + `RESULT=SUCCESS` | ✅ Completed, output valid |
| `AGY_HUNG_AFTER_OUTPUT=1` | ✅ **Benign** — output complete, process reaped |
| `AGY_EXIT_CODE=124` with non-empty output | ⚠️ Benign timeout-after-output |
| `RESULT=FAILURE_NO_OUTPUT` / `FAILURE_AGY_STATUS` | ❌ Real failure |
| `AGY_JSON_STATUS=ERROR` / `error: context canceled` | ❌ Real failure |
| `pab control status` → `interrupted` / `exit_code: 137` | ❌ Process died; check memory pressure |
| `pab run dispatch` → `settled` | ⚠️ **Meaningless** (simulated) |

---

## 8. Scripts & Wrappers

### 8.1 `projects/pab/scripts/agy_task_runner.sh` (created)

Reliable headless AGY executor (no screen). Handles L1–L4, L6, L7:

```bash
agy_task_runner.sh <workspace_dir> <output_file> <prompt>
# env: AGY_MODEL, AGY_TIMEOUT, AGY_PRINT_TIMEOUT, AGY_WAIT_GRACE
# exit: 0 = success, 3 = failure, 4 = usage error
```

Key behaviours:
- Correct flag ordering (`--output-format json` before `--print`).
- `--dangerously-skip-permissions` always applied.
- stdout/stderr → files (never an unread pipe).
- Polls for output; once output appears, gives a grace period, then reaps a hung AGY.
- Parses the AGY JSON envelope → writes the response text to `<output_file>`,
  reports `AGY_JSON_STATUS`, `AGY_CONVERSATION_ID`, `AGY_DURATION_SECONDS`.

### 8.2 `projects/pab/scripts/agy_screen_runner.sh` + `agy_screen_worker.py` (created)

Screen-based persistent-session executor for long/streaming jobs.

`agy_screen_runner.sh`:

```bash
agy_screen_runner.sh start   <session> <workspace> <output> <prompt>
agy_screen_runner.sh status  <session>
agy_screen_runner.sh capture <session> <dest_file>
agy_screen_runner.sh send    <session> <command>
agy_screen_runner.sh kill    <session>
```

`agy_screen_worker.py` (runs inside the screen session):

- Spawns AGY with `--output-format json` and correct flag ordering.
- stdout/stderr → files (never an unread pipe).
- **Reaps AGY early**: polls the JSON envelope and terminates the child as soon as
  `status == SUCCESS` with a non-empty response. This is required because AGY 1.5.12
  does not exit after completing a turn (`AGY_EXIT_CODE=-9` = SIGKILL by our reaper,
  `WORKER_REAPED_AFTER_OUTPUT`).
- Writes the parsed response to `<output>` and diagnostics to `<output>.err`.
- Ends with `exec bash` so the screen session **stays alive** for reconnection,
  capture, and command injection after the task completes.

**Verified**: full start → monitor → capture → collect → kill cycle passed (see §4.2b).

### 7.2 Choosing between the two execution paths

| Need | Use | Why |
| :--- | :--- | :--- |
| Simple task, want the output | `agy_task_runner.sh` | Simplest, most reliable, exit code = verdict |
| Task must be watched live / inject commands / reconnect | `agy_screen_runner.sh` | Persistent screen session, capture + send |
| Only need the PAB audit trail | `pab run dispatch --dry-run --json` | No real process started |
| Real PAB-spawned process (lifecycle events) | `pab control launch` | Real PID, but no output capture and orphans on CLI exit |

> **Do not** use `pab run dispatch` (without `--dry-run`) for real work — it simulates (§3.1).

### 7.3 Concurrency guard (required on this host)

AGY runs are **not** safe to parallelise here. Before launching:

```bash
pgrep -f "agy --output-format json" >/dev/null && echo "AGY_BUSY - defer" || echo "AGY_FREE"
```

Observed: a concurrent AGY-Sales run holding 3.5 GB forced the kernel into memory
pressure and killed concurrent AGY runs with `error: interrupted`.

### 7.4 Recommended wrapper for PAB audit trail

Since `pab control launch` cannot capture output, use the runner for execution and
`pab run dispatch --dry-run` for the audit row:

```bash
pab run dispatch --agent agy --task <task_id> --run <run_id> --dry-run --json
```

---

## 9. Acceptance Criteria

- [x] PAB CLI can be controlled programmatically
- [x] AGY CLI can be launched and given instructions
- [x] An agent can be assigned a real task
- [x] Long-running tasks can execute without blocking the main agent
- [x] Execution can be monitored through screen
- [x] Results and logs can be retrieved
- [x] Completion can be independently verified
- [x] Failed or stuck tasks can be detected and handled

**Conditional flag:** `pab run dispatch` does **not** satisfy "an agent can be assigned a
real task" on its own — it simulates. The acceptance criteria are met via
`pab control launch` + `agy_task_runner.sh`.

---

## 10. Open Items / Recommendations

1. **Upstream fix** — `pab/core/orchestration_engine.py` should either implement a real
   launch for all providers or mark simulated dispatches with
   `metadata["simulated"] = true` so automation can detect them.
2. **Upstream fix** — `execution_supervisor.py` should read the PIPE (reader thread) and
   persist stdout/stderr to disk; it should also detect orphaned children by PID rather
   than relying on in-memory `_running_processes`.
3. **Housekeeping** — ~6 stale AGY interactive sessions (PIDs 3961, 3131453, 3268164,
   3316256, 4169398, 4189797) hold ≈ 1 GB on a host with no swap. Review and reap.
4. **Watchdog** — add a periodic sweep that reaps hung AGY processes and frees memory.
5. **AGY upstream** — report the `--print` never-exits defect and the `--print` argument
   swallowing to Google.

---

## Appendix A — Reproducible Evidence Index

| Claim | Artifact |
| :--- | :--- |
| Simulator source | `projects/pab/src/pab/core/orchestration_engine.py` L295–303 |
| Real launch source | `projects/pab/src/pab/core/execution_supervisor.py` L112 |
| Real launch code | `projects/pab/src/pab/providers/agy/adapter.py` (no `launch` override → default path) |
| AGY verified outputs | `/tmp/agy_fix.out`, `/tmp/agy_r3.out`, `/tmp/final_e2e.out` |
| Wrapper logs | `/tmp/agy_r3.out.err`, `/tmp/final_e2e.out.err` |
| PAB run | `run-b87bee2a73` (SQLite `~/.pab/pab.db`) |
| PAB task | `task-24158127` |
| PAB dispatch (simulated) | `disp-38c18d98` |
| PAB control executions | `exec-233cfb98fd34`, `exec-587957b93fa8`, `exec-491a63de99dc` |
| PAB message | `msg-af54b0421e` |
| Runner script | `projects/pab/scripts/agy_task_runner.sh` |
| Screen runner | `projects/pab/scripts/agy_screen_runner.sh` |
| Screen worker | `projects/pab/scripts/agy_screen_worker.py` |
| Verified screen lifecycle | §5.6 (single-exec, 9 steps, all passed) |
