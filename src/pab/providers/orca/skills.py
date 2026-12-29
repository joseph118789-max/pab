"""Orca bot skill management.

Skills live per bot in ``~/.orca/bots/<bot>/skills/<name>/SKILL.md`` (Orca also
exposes them through ``.agents/skills``). Orca additionally reports skills
installed globally via ``orca skills installed``.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from pab.core.models.skill import CanonicalSkill
from pab.providers.orca.config import (
    default_bot_dir,
    list_bot_dirs,
    resolve_bot_dir,
    run_orca_json,
)


def _read_skill_dir(sdir: Path) -> Dict[str, Any]:
    desc = ""
    version = "1.0.0"
    try:
        text = (sdir / "SKILL.md").read_text(encoding="utf-8")
        if text.startswith("---"):
            parts = text.split("---", 2)
            if len(parts) >= 3:
                meta = yaml.safe_load(parts[1]) or {}
                desc = meta.get("description", "")
                version = meta.get("metadata", {}).get("version") or meta.get("version", "1.0.0")
    except Exception:
        pass
    return {"description": desc, "version": version}


def list_orca_skills(
    home_dir: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
    bot: Optional[str] = None,
    include_cli: bool = True,
) -> List[Dict[str, Any]]:
    """List skills available to Orca bots (per-bot and globally installed)."""
    skills: List[Dict[str, Any]] = []
    seen = set()

    bot_dirs = [resolve_bot_dir(bot, home_dir)] if bot else list_bot_dirs(home_dir)
    for bot_dir in [d for d in bot_dirs if d]:
        base = bot_dir / "skills"
        if not base.is_dir():
            continue
        for sdir in sorted(base.iterdir()):
            if not sdir.is_dir() or not (sdir / "SKILL.md").is_file():
                continue
            key = (bot_dir.name, sdir.name)
            if key in seen:
                continue
            seen.add(key)
            skills.append({
                "name": sdir.name,
                "bot": bot_dir.name,
                "scope": "bot",
                "path": str(sdir),
                **_read_skill_dir(sdir),
            })

    if include_cli and not bot:
        res = run_orca_json(["skills", "installed"])
        if res.get("ok"):
            for entry in (res.get("result") or {}).get("skills") or []:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("name")
                if not name or ("global", name) in seen:
                    continue
                seen.add(("global", name))
                skills.append({
                    "name": name,
                    "bot": None,
                    "scope": "global",
                    "description": entry.get("description", ""),
                    "version": None,
                    "path": None,
                    "providers": entry.get("providers", []),
                    "source": entry.get("sourceLabel"),
                })

    return skills


def install_orca_skill(
    skill: CanonicalSkill,
    home_dir: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
    bot: Optional[str] = None,
) -> bool:
    """Install an Open Agent Skill into an Orca bot's skills directory."""
    bot_dir = resolve_bot_dir(bot, home_dir) if bot else default_bot_dir(home_dir)
    if not bot_dir:
        return False

    target_dir = bot_dir / "skills" / skill.manifest.name
    target_dir.mkdir(parents=True, exist_ok=True)

    if skill.source_path and Path(skill.source_path).is_dir():
        shutil.copytree(Path(skill.source_path), target_dir, dirs_exist_ok=True)
    else:
        meta = yaml.safe_dump(skill.manifest.model_dump(), sort_keys=False)
        (target_dir / "SKILL.md").write_text(
            f"---\n{meta}---\n\n{skill.body}\n", encoding="utf-8"
        )
    return True


def remove_orca_skill(
    skill_name: str,
    home_dir: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
    bot: Optional[str] = None,
) -> bool:
    """Remove a skill from one bot, or from every bot when none is named."""
    bot_dirs = [resolve_bot_dir(bot, home_dir)] if bot else list_bot_dirs(home_dir)
    removed = False
    for bot_dir in [d for d in bot_dirs if d]:
        candidate = bot_dir / "skills" / skill_name
        if candidate.is_dir():
            shutil.rmtree(candidate, ignore_errors=True)
            removed = True
    return removed
