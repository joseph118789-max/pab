"""Orca bot configuration, path discovery, and CLI access.

Orca stores one directory per bot under ``~/.orca/bots/<name>/``. A directory
qualifies as a bot when it carries ``bot.json``. Orca itself owns and rewrites
``bot.json``, ``AGENTS.md`` and ``CLAUDE.md``; PAB therefore never writes those
files for an existing bot and keeps its own canonical overlay in ``.pab/``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from pab.core.orca_bridge import resolve_orca_cli

BOT_MANIFEST_FILENAME = "bot.json"
PAB_OVERLAY_DIRNAME = ".pab"
PAB_AGENT_FILENAME = "agent.json"
SOUL_FILENAME = "SOUL.md"
MEMORY_FILENAME = "MEMORY.md"

# Files Orca owns and rewrites; PAB must never modify them.
ORCA_OWNED_FILENAMES = (BOT_MANIFEST_FILENAME, "AGENTS.md", "CLAUDE.md")


def get_orca_home() -> Path:
    """Resolve Orca home directory, respecting ORCA_HOME or defaulting to ~/.orca."""
    env_home = os.environ.get("ORCA_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".orca").resolve()


def get_orca_bots_dir(home_dir: Optional[Path] = None) -> Path:
    """Resolve the directory holding Orca bot homes."""
    return (home_dir or get_orca_home()) / "bots"


def get_orca_bin() -> Optional[str]:
    """Resolve the authoritative Orca CLI binary.

    Reuses the orchestration bridge resolution so that ``orca-ide`` is preferred
    over the unrelated GNOME ``orca`` screen reader on Linux.
    """
    return resolve_orca_cli()


def run_orca_json(args: List[str], timeout: float = 20.0) -> Dict[str, Any]:
    """Run an Orca CLI command with ``--json`` framing and return the parsed result.

    Returns ``{"ok": False, "error": ...}`` when the CLI is missing, times out,
    or reports a failure. Callers must treat every field as optional.
    """
    bin_path = get_orca_bin()
    if not bin_path:
        return {"ok": False, "error": "Orca CLI executable not found on system"}

    cmd = [bin_path] + list(args)
    if "--json" not in cmd:
        cmd.append("--json")

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "error": str(exc)}

    stdout = (proc.stdout or "").strip()
    if stdout:
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": stdout,
                "stderr": (proc.stderr or "").strip(),
            }
        if isinstance(data, dict):
            if "ok" not in data:
                data["ok"] = proc.returncode == 0
            return data
        return {"ok": proc.returncode == 0, "result": data}

    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stderr": (proc.stderr or "").strip(),
    }


def list_bot_dirs(home_dir: Optional[Path] = None) -> List[Path]:
    """Return every Orca bot directory (directories carrying bot.json)."""
    bots_dir = get_orca_bots_dir(home_dir)
    if not bots_dir.is_dir():
        return []
    return sorted(
        d for d in bots_dir.iterdir() if d.is_dir() and (d / BOT_MANIFEST_FILENAME).is_file()
    )


def read_bot_manifest(bot_dir: Path) -> Dict[str, Any]:
    """Read a bot's bot.json manifest, tolerating malformed files."""
    manifest_path = Path(bot_dir) / BOT_MANIFEST_FILENAME
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def get_overlay_path(bot_dir: Path) -> Path:
    """Path of the PAB canonical overlay inside a bot directory."""
    return Path(bot_dir) / PAB_OVERLAY_DIRNAME / PAB_AGENT_FILENAME


def read_overlay(bot_dir: Path) -> Optional[Dict[str, Any]]:
    """Read the PAB canonical overlay for a bot, if PAB manages it."""
    path = get_overlay_path(bot_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def resolve_bot_dir(agent_id: str, home_dir: Optional[Path] = None) -> Optional[Path]:
    """Resolve a bot directory by directory name or by manifest bot name."""
    for bot_dir in list_bot_dirs(home_dir):
        if bot_dir.name == agent_id:
            return bot_dir
    lowered = agent_id.lower()
    for bot_dir in list_bot_dirs(home_dir):
        name = str(read_bot_manifest(bot_dir).get("name", "")).lower()
        if name and name == lowered:
            return bot_dir
    return None


def default_bot_dir(home_dir: Optional[Path] = None) -> Optional[Path]:
    """Pick the bot PAB writes to when no bot is named explicitly."""
    env_bot = os.environ.get("PAB_ORCA_BOT", "").strip()
    if env_bot:
        return resolve_bot_dir(env_bot, home_dir)
    dirs = list_bot_dirs(home_dir)
    return dirs[0] if dirs else None


def first_paragraph(text: str) -> str:
    """Return the first non-heading, non-empty paragraph of a Markdown document."""
    for block in text.split("\n\n"):
        cleaned = block.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        return " ".join(line.strip() for line in cleaned.splitlines())
    return ""
