# ADR 0011: Orca Bot Provider Adapter

## Status
Accepted

## Context
Orca ADE hosts *bots*: one directory per bot under `~/.orca/bots/<name>/` carrying
`bot.json`, `SOUL.md`, `AGENTS.md`, `MEMORY.md`, `skills/` and an optional `memory`
symlink. PAB already interoperated with Orca at the orchestration layer
(`pab.core.orca_bridge`, ADR 0007) and at the shared-memory layer
(`pab memory shared`, bot kind `orca`), but Orca bots were invisible to the
provider registry: `pab doctor`, `pab providers list`, agent/skill/session
inventory and `pab memory import` had no Orca entry.

Orca owns and rewrites `bot.json`, `AGENTS.md` and `CLAUDE.md` inside a bot
directory, and its `MEMORY.md` is reconciled by Orca (lines removed any other
way are restored). Chat transcripts are not exposed through the Orca CLI.

## Decision
Add a first-class read-mostly provider adapter, `pab.providers.orca.OrcaAdapter`
(provider key `orca`), registered in `ProviderRegistry`.

1. **Ownership rule:** PAB never writes Orca-owned files (`bot.json`, `AGENTS.md`,
   `CLAUDE.md`) for an existing bot, and never edits `MEMORY.md`. PAB writes only
   bot-owned `SOUL.md` plus its own canonical overlay `.pab/agent.json`.
2. **Preferences via CLI:** agent/model/effort changes go through
   `orca bot set --bot <name>`, not through manifest edits.
3. **Destructive guard:** `delete_agent` removes a bot directory only when the PAB
   overlay is present (i.e. PAB created it); Orca-owned bots are refused. Deploying
   onto an existing unmanaged bot is likewise refused unless the canonical profile
   opts in with `providers.orca.extensions.adopt = true`.
4. **Honest sessions:** chats are discovered via `orca bot chats --all`; exported
   sessions carry chat metadata only and set `metadata.transcript_available=false`.
   `resume_session` maps to `orca bot chats open` (reopen chat with history) and is
   reported as `chat_reopen`, not `native_resume`.
5. **Memory:** bot `MEMORY.md` and local `memory/*.md` are imported as untrusted;
   a `memory` symlink to the shared store is skipped so shared memory is not
   duplicated as bot-local memory.
6. **CLI resolution:** reuses `resolve_orca_cli()` so `ORCA_CLI_COMMAND` and
   `orca-ide` take precedence over an unrelated `orca` binary on `PATH`.

## Consequences
### Positive
- Orca bots appear in `pab doctor` / `pab providers list` alongside the other runtimes.
- Canonical agents can be deployed as Orca bots and imported back without
  corrupting Orca-managed state.
- Skills, memory and chats are inventoried uniformly.

### Negative / Trade-offs
- Session export is metadata-only until Orca exposes transcripts via CLI.
- Bots PAB did not create cannot be deleted through PAB (deliberate).
- `pab switch --to orca` is intentionally not offered: Orca is a host runtime,
  not a destination agent CLI.
