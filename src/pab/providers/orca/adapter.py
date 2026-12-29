"""Orca Bot Provider Adapter."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from pab.core.models.agent import CanonicalAgentDefinition
from pab.core.models.session import NormalizedSession
from pab.core.models.skill import CanonicalSkill
from pab.providers.base import AgentAdapter
from pab.providers.orca.agents import (
    compile_orca_bot,
    delete_orca_bot,
    export_orca_bot,
    list_orca_bots,
)
from pab.providers.orca.config import (
    get_orca_bin,
    get_orca_home,
    read_overlay,
    resolve_bot_dir,
    run_orca_json,
)
from pab.providers.orca.memory import list_orca_memories
from pab.providers.orca.sessions import (
    export_orca_session,
    list_orca_sessions,
)
from pab.providers.orca.skills import (
    install_orca_skill,
    list_orca_skills,
    remove_orca_skill,
)


class OrcaAdapter(AgentAdapter):
    """Adapter for Orca bots (Orca ADE host runtime)."""

    def __init__(
        self,
        home_dir: Optional[Path] = None,
        workspace_root: Optional[Path] = None,
        bot: Optional[str] = None,
    ):
        self._home = home_dir or get_orca_home()
        self._workspace_root = workspace_root
        self._bot = bot

    def get_executable_path(self) -> Optional[str]:
        return get_orca_bin()

    def supported_operations(self) -> List[str]:
        return [
            "discover",
            "capabilities",
            "list_agents",
            "get_agent",
            "create_agent",
            "update_agent",
            "delete_agent",
            "list_skills",
            "install_skill",
            "remove_skill",
            "list_sessions",
            "export_session",
            "list_memories",
            "reopen_chat",
        ]

    @property
    def name(self) -> str:
        return "orca"

    @property
    def display_name(self) -> str:
        return "Orca (Bots)"

    def detect(self) -> bool:
        return bool(get_orca_bin() or self._home.is_dir())

    def version(self) -> Optional[str]:
        bin_path = get_orca_bin()
        if not bin_path:
            return None
        try:
            proc = subprocess.run(
                [bin_path, "--version"], capture_output=True, text=True, timeout=10
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip().splitlines()[0]
        except Exception:
            pass
        return None

    def capabilities(self) -> Dict[str, Any]:
        return {
            "provider": "orca",
            "display_name": "Orca (Bots)",
            "agent_management": True,
            "bots": True,
            "markdown_agents": True,
            "skills": True,
            "memory": True,
            "sessions": True,
            "native_resume": False,
            "chat_reopen": True,
            "orchestration": True,
            "instruction_files": ["SOUL.md", "AGENTS.md", "MEMORY.md"],
            "skill_formats": ["open-agent-skills"],
            "orca_owned_files": ["bot.json", "AGENTS.md", "CLAUDE.md"],
        }

    # ------------------------------------------------------------------
    # Agents (bots)
    # ------------------------------------------------------------------
    def list_agents(self) -> List[Dict[str, Any]]:
        return list_orca_bots(self._home, self._workspace_root)

    def get_agent(self, agent_id: str) -> Optional[Dict[str, Any]]:
        for a in self.list_agents():
            if a["id"] == agent_id or str(a.get("name", "")).lower() == agent_id.lower():
                return a
        return None

    def create_agent(self, definition: CanonicalAgentDefinition) -> Dict[str, Any]:
        return compile_orca_bot(definition, self._home, self._workspace_root)

    def update_agent(self, agent_id: str, definition: CanonicalAgentDefinition) -> Dict[str, Any]:
        return compile_orca_bot(definition, self._home, self._workspace_root)

    def delete_agent(self, agent_id: str) -> bool:
        return delete_orca_bot(agent_id, self._home)

    def export_canonical_agent(self, agent_id: str) -> Optional[CanonicalAgentDefinition]:
        return export_orca_bot(agent_id, self._home)

    # ------------------------------------------------------------------
    # Skills
    # ------------------------------------------------------------------
    def list_skills(self) -> List[Dict[str, Any]]:
        return list_orca_skills(self._home, self._workspace_root, bot=self._bot)

    def install_skill(self, skill: CanonicalSkill) -> bool:
        return install_orca_skill(skill, self._home, self._workspace_root, bot=self._bot)

    def remove_skill(self, skill_id: str) -> bool:
        return remove_orca_skill(skill_id, self._home, self._workspace_root, bot=self._bot)

    # ------------------------------------------------------------------
    # Memory
    # ------------------------------------------------------------------
    def list_memories(self) -> List[Any]:
        return list_orca_memories(self._home, self._workspace_root)

    # ------------------------------------------------------------------
    # Sessions (chats)
    # ------------------------------------------------------------------
    def list_sessions(self) -> List[Dict[str, Any]]:
        return list_orca_sessions(self._home, bot=self._bot)

    def export_session(self, session_id: str) -> Optional[NormalizedSession]:
        return export_orca_session(session_id, self._home)

    def resume_session(self, session_id: str) -> bool:
        """Reopen an Orca chat tab with its history.

        Orca has no agent-session resume; ``bot chats open`` restores the chat
        and its history in the Orca UI, which is the closest equivalent.
        """
        clean = session_id.removeprefix("orca:")
        if ":" not in clean:
            return False
        bot_key, chat_id = clean.split(":", 1)
        for agent in list_orca_bots(self._home, self._workspace_root, include_cli=False):
            if agent["id"] != bot_key:
                continue
            res = run_orca_json(["bot", "chats", "open", chat_id, "--bot", agent["name"]])
            return bool(res.get("ok"))
        return False

    def validate(self, definition: CanonicalAgentDefinition) -> List[str]:
        warnings: List[str] = []
        orca_cfg = definition.providers.get("orca")
        agent = orca_cfg.extensions.get("agent") if orca_cfg else None
        if not agent:
            warnings.append(
                "No Orca agent set (providers.orca.extensions.agent); PAB will default to 'claude' when creating a bot."
            )
        if definition.instructions.system_prompt and definition.instructions.soul_prompt:
            warnings.append(
                "Orca bots read SOUL.md; PAB writes system_prompt into SOUL.md and ignores soul_prompt."
            )

        bot_dir = resolve_bot_dir(definition.id, self._home)
        if bot_dir and read_overlay(bot_dir) is None:
            adopt = bool(orca_cfg.extensions.get("adopt")) if orca_cfg else False
            if not adopt:
                warnings.append(
                    f"Orca bot '{definition.id}' already exists and is not managed by PAB; "
                    "deploy will refuse to overwrite its SOUL.md unless "
                    "providers.orca.extensions.adopt = true."
                )
        return warnings
