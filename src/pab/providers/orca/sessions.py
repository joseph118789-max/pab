"""Orca bot chat (session) discovery and export.

Orca exposes chats through ``orca bot chats``. Chat transcripts are not
readable through the CLI, so exported sessions carry chat metadata only and say
so explicitly in their metadata rather than inventing transcript content.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from pab.core.models.session import NormalizedSession, SessionContext
from pab.providers.orca.config import list_bot_dirs, read_bot_manifest, run_orca_json

SESSION_ID_PREFIX = "orca:"


def _bot_names(home_dir: Optional[Path]) -> List[Dict[str, str]]:
    return [
        {"dir": d.name, "name": str(read_bot_manifest(d).get("name") or d.name)}
        for d in list_bot_dirs(home_dir)
    ]


def _list_chats(bot_name: str, include_closed: bool = True) -> List[Dict[str, Any]]:
    args = ["bot", "chats", "--bot", bot_name]
    if include_closed:
        args.append("--all")
    res = run_orca_json(args)
    if not res.get("ok"):
        return []
    return [c for c in ((res.get("result") or {}).get("chats") or []) if isinstance(c, dict)]


def _ms_to_iso(value: Any) -> Optional[str]:
    try:
        from datetime import datetime, timezone

        return datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc).isoformat()
    except Exception:
        return None


def list_orca_sessions(
    home_dir: Optional[Path] = None,
    bot: Optional[str] = None,
    include_closed: bool = True,
) -> List[Dict[str, Any]]:
    """Discover Orca bot chats as PAB sessions."""
    sessions: List[Dict[str, Any]] = []
    bots = _bot_names(home_dir)
    if bot:
        lowered = bot.lower()
        bots = [b for b in bots if b["dir"].lower() == lowered or b["name"].lower() == lowered]

    for b in bots:
        for chat in _list_chats(b["name"], include_closed=include_closed):
            chat_id = chat.get("id")
            if not chat_id:
                continue
            sessions.append({
                "id": f"{SESSION_ID_PREFIX}{b['dir']}:{chat_id}",
                "project": b["name"],
                "bot": b["dir"],
                "chat_id": chat_id,
                "title": chat.get("title"),
                "closed": bool(chat.get("closed", False)),
                "home": bool(chat.get("home", False)),
                "modified_at": _ms_to_iso(chat.get("lastActivityAt")),
                "last_asked": chat.get("lastAsked"),
                "last_said": chat.get("lastSaid"),
            })
    return sessions


def export_orca_session(
    session_id: str,
    home_dir: Optional[Path] = None,
) -> Optional[NormalizedSession]:
    """Export an Orca chat as a normalized session (metadata only)."""
    clean = session_id
    if clean.startswith(SESSION_ID_PREFIX):
        clean = clean[len(SESSION_ID_PREFIX):]
    if ":" not in clean:
        return None
    bot_key, chat_id = clean.split(":", 1)

    for session in list_orca_sessions(home_dir=home_dir, bot=bot_key, include_closed=True):
        if session["chat_id"] != chat_id:
            continue
        ctx = SessionContext(
            task_summary=session.get("title") or f"Orca chat {chat_id}",
            original_objective=session.get("last_asked") or "",
            completed_work=[session["last_said"]] if session.get("last_said") else [],
        )
        return NormalizedSession(
            id=f"orca-{bot_key}-{chat_id}",
            source_provider="orca",
            source_session_id=chat_id,
            project=session.get("project") or bot_key,
            context=ctx,
            metadata={
                "bot": bot_key,
                "chat_id": chat_id,
                "closed": session.get("closed"),
                "home": session.get("home"),
                "last_activity_at": session.get("modified_at"),
                "transcript_available": False,
                "note": "Orca does not expose chat transcripts through its CLI; only chat metadata was exported.",
            },
        )
    return None
