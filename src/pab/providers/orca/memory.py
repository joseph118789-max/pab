"""Orca bot memory reader.

Each bot keeps ``MEMORY.md`` (one line per fact) plus ``memory/<topic>.md``.
When a bot's ``memory`` entry is a symlink to the PAB shared memory root, the
shared store is skipped here to avoid re-importing it as bot-local memory.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from pab.core.models.memory import MemoryItem
from pab.providers.orca.config import MEMORY_FILENAME, list_bot_dirs


def list_orca_memories(
    home_dir: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
) -> List[MemoryItem]:
    """Collect memory from every Orca bot on this host."""
    memories: List[MemoryItem] = []

    for bot_dir in list_bot_dirs(home_dir):
        memory_md = bot_dir / MEMORY_FILENAME
        if memory_md.is_file():
            try:
                content = memory_md.read_text(encoding="utf-8")
            except Exception:
                content = ""
            if content.strip():
                memories.append(MemoryItem(
                    id=f"orca-{bot_dir.name}-memory-md",
                    title=f"{bot_dir.name} MEMORY.md",
                    content=content,
                    scope="agent",
                    source_provider="orca",
                    source_path=str(memory_md),
                    agent_id=bot_dir.name,
                    untrusted=True,
                ))

        mem_dir = bot_dir / "memory"
        if not mem_dir.is_dir() or mem_dir.is_symlink():
            # Symlinked memory points at the shared store; PAB indexes that separately.
            continue
        for mf in sorted(mem_dir.glob("*.md")):
            try:
                content = mf.read_text(encoding="utf-8")
            except Exception:
                continue
            memories.append(MemoryItem(
                id=f"orca-{bot_dir.name}-mem-{mf.stem}",
                title=f"{bot_dir.name}: {mf.stem.replace('-', ' ').title()}",
                content=content,
                scope="agent",
                source_provider="orca",
                source_path=str(mf),
                agent_id=bot_dir.name,
                untrusted=True,
            ))

    return memories
