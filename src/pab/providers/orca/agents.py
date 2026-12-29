"""Orca bot inventory and canonical agent compilation.

Orca owns ``bot.json``, ``AGENTS.md`` and ``CLAUDE.md`` and rewrites them, so
PAB writes only bot-owned files (``SOUL.md``) plus its own overlay in
``.pab/agent.json``. Agent/model/effort preferences are applied through
``orca bot set`` rather than by editing Orca's manifest.
"""

from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from pab.core.exceptions import AgentValidationError
from pab.core.models.agent import (
    AgentIdentity,
    AgentInstructions,
    AgentPreferences,
    CanonicalAgentDefinition,
    ProviderConfig,
)
from pab.providers.orca.config import (
    SOUL_FILENAME,
    first_paragraph,
    get_orca_bots_dir,
    get_overlay_path,
    list_bot_dirs,
    read_bot_manifest,
    read_overlay,
    resolve_bot_dir,
    run_orca_json,
)

DEFAULT_ORCA_AGENT = "claude"


def _cli_bots() -> Dict[str, Dict[str, Any]]:
    """Return runtime bot records from ``orca bot list`` keyed by lowercase name."""
    res = run_orca_json(["bot", "list"])
    if not res.get("ok"):
        return {}
    bots = (res.get("result") or {}).get("bots") or []
    return {str(b.get("name", "")).lower(): b for b in bots if isinstance(b, dict)}


def list_orca_bots(
    home_dir: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
    include_cli: bool = True,
) -> List[Dict[str, Any]]:
    """List Orca bots discovered on disk, enriched with runtime metadata."""
    cli_bots = _cli_bots() if include_cli else {}
    agents: List[Dict[str, Any]] = []

    for bot_dir in list_bot_dirs(home_dir):
        manifest = read_bot_manifest(bot_dir)
        name = manifest.get("name") or bot_dir.name
        runtime = cli_bots.get(str(name).lower(), {})
        soul_path = bot_dir / SOUL_FILENAME
        soul_text = ""
        if soul_path.is_file():
            try:
                soul_text = soul_path.read_text(encoding="utf-8")
            except Exception:
                soul_text = ""

        agents.append({
            "id": bot_dir.name,
            "name": name,
            "description": runtime.get("specialty") or first_paragraph(soul_text),
            "role": f"Orca bot ({manifest.get('agent', 'unknown')})",
            "agent": manifest.get("agent"),
            "bot_id": manifest.get("id"),
            "paused": runtime.get("paused", False),
            "chats": (runtime.get("chats") or {}).get("count"),
            "config_dir": str(bot_dir),
            "managed_by_pab": read_overlay(bot_dir) is not None,
        })

    return agents


def _render_soul(definition: CanonicalAgentDefinition) -> str:
    lines = [f"# {definition.name}", ""]
    if definition.description:
        lines.extend([definition.description, ""])
    lines.append("## How I work")
    lines.append(f"- Role: {definition.identity.role}")
    if definition.identity.persona:
        lines.append(f"- Persona: {definition.identity.persona}")
    if definition.identity.objective:
        lines.append(f"- Objective: {definition.identity.objective}")
    lines.append(f"- Style: {definition.identity.style}")
    if definition.instructions.system_prompt:
        lines.extend(["", "## Instructions", "", definition.instructions.system_prompt])
    return "\n".join(lines).rstrip() + "\n"


def _apply_bot_preferences(bot_name: str, definition: CanonicalAgentDefinition) -> List[str]:
    """Apply agent/model/effort through ``orca bot set``. Returns applied flags."""
    orca_cfg = definition.providers.get("orca")
    extensions = orca_cfg.extensions if orca_cfg else {}

    agent = extensions.get("agent")
    model = orca_cfg.model if orca_cfg and orca_cfg.model else None
    if not model and definition.preferences.model != "inherit":
        model = definition.preferences.model
    effort = definition.preferences.reasoning_effort
    if effort == "inherit":
        effort = None

    if not any([agent, model, effort]):
        return []

    args = ["bot", "set", "--bot", bot_name]
    if agent:
        args.extend(["--agent", str(agent)])
    if model:
        args.extend(["--model", str(model)])
    if effort:
        args.extend(["--effort", str(effort)])

    res = run_orca_json(args)
    if not res.get("ok"):
        return []
    applied = []
    if agent:
        applied.append("agent")
    if model:
        applied.append("model")
    if effort:
        applied.append("effort")
    return applied


def compile_orca_bot(
    definition: CanonicalAgentDefinition,
    home_dir: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Create or update an Orca bot from a canonical agent definition."""
    bots_dir = get_orca_bots_dir(home_dir)
    bot_dir = bots_dir / definition.id
    created = not bot_dir.is_dir()
    existed = (bot_dir / "bot.json").is_file()

    orca_cfg = definition.providers.get("orca")
    adopt = bool(orca_cfg.extensions.get("adopt")) if orca_cfg else False
    if existed and read_overlay(bot_dir) is None and not adopt:
        raise AgentValidationError(
            f"Orca bot '{definition.id}' already exists and is not managed by PAB. "
            "Refusing to overwrite its SOUL.md. Set "
            "providers.orca.extensions.adopt = true to take it over explicitly."
        )

    bot_dir.mkdir(parents=True, exist_ok=True)

    desired_agent = (
        (orca_cfg.extensions.get("agent") if orca_cfg else None) or DEFAULT_ORCA_AGENT
    )

    manifest_path = bot_dir / "bot.json"
    if created and not manifest_path.is_file():
        manifest = {
            "id": str(uuid.uuid4()),
            "name": definition.name,
            "agent": desired_agent,
            "avatar": definition.identity.avatar_emoji or "mascot:D1",
            "members": [],
        }
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    # SOUL.md is bot-owned; Orca does not rewrite it.
    (bot_dir / SOUL_FILENAME).write_text(_render_soul(definition), encoding="utf-8")

    overlay_path = get_overlay_path(bot_dir)
    overlay_path.parent.mkdir(parents=True, exist_ok=True)
    overlay = {
        "managed_by": "pab",
        "schema_version": "1.0",
        "agent": definition.model_dump(mode="json"),
    }
    overlay_path.write_text(json.dumps(overlay, indent=2) + "\n", encoding="utf-8")

    manifest = read_bot_manifest(bot_dir)
    bot_name = manifest.get("name") or definition.name
    applied = _apply_bot_preferences(bot_name, definition)

    return {
        "path": str(bot_dir),
        "agent_id": definition.id,
        "bot_name": bot_name,
        "created": created,
        "applied_preferences": applied,
    }


def delete_orca_bot(agent_id: str, home_dir: Optional[Path] = None) -> bool:
    """Delete a bot directory, but only when PAB created it (overlay present)."""
    bot_dir = resolve_bot_dir(agent_id, home_dir)
    if not bot_dir:
        return False
    if read_overlay(bot_dir) is None:
        # Orca-owned bot: refuse to remove it.
        return False
    shutil.rmtree(bot_dir, ignore_errors=True)
    return not bot_dir.exists()


def export_orca_bot(
    agent_id: str,
    home_dir: Optional[Path] = None,
) -> Optional[CanonicalAgentDefinition]:
    """Import an Orca bot into a canonical agent definition."""
    bot_dir = resolve_bot_dir(agent_id, home_dir)
    if not bot_dir:
        return None

    overlay = read_overlay(bot_dir)
    if overlay and isinstance(overlay.get("agent"), dict):
        try:
            return CanonicalAgentDefinition.model_validate(overlay["agent"])
        except Exception:
            pass

    manifest = read_bot_manifest(bot_dir)
    soul_path = bot_dir / SOUL_FILENAME
    soul_text = ""
    if soul_path.is_file():
        try:
            soul_text = soul_path.read_text(encoding="utf-8")
        except Exception:
            soul_text = ""

    runtime_agent = manifest.get("agent") or "unknown"
    return CanonicalAgentDefinition(
        id=bot_dir.name,
        name=manifest.get("name") or bot_dir.name,
        description=first_paragraph(soul_text),
        identity=AgentIdentity(role=f"Orca bot ({runtime_agent})"),
        instructions=AgentInstructions(soul_prompt=str(soul_path)),
        preferences=AgentPreferences(),
        providers={
            "orca": ProviderConfig(
                enabled=True,
                workspace=str(bot_dir),
                extensions={"agent": runtime_agent, "bot_id": manifest.get("id")},
            )
        },
    )
