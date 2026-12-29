"""Host-level shared memory management across Orca, OpenClaw, and Hermes."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
from typing import Any, Literal, Optional, Sequence
import uuid

from pydantic import BaseModel, Field

from pab.core.security import redact_secrets, validate_safe_path
from pab.providers.openclaw.config import get_openclaw_home

SHARED_SUBDIRS = ("journal", "projects", "decisions", "knowledge", "tasks")
POLICY_MARKER_BEGIN = "<!-- PAB_SHARED_MEMORY_POLICY:BEGIN -->"
POLICY_MARKER_END = "<!-- PAB_SHARED_MEMORY_POLICY:END -->"
MANIFEST_FILENAME = ".pab-manifest.json"
LOCKS_DIRNAME = ".locks"

BotKind = Literal["orca", "openclaw", "hermes"]
ActionStatus = Literal["planned", "applied", "skipped", "unchanged", "error"]
SharedCategory = Literal["journal", "projects", "decisions", "knowledge", "tasks"]

ALL_BOTS: tuple[BotKind, ...] = ("orca", "openclaw", "hermes")


class SharedMemoryPaths(BaseModel):
    """Resolved host paths for shared memory and target bots."""

    shared_dir: Path
    memory_root: Path
    orca_dir: Optional[Path] = None
    openclaw_home: Path
    openclaw_workspace: Path
    hermes_home: Path
    hermes_profile: Optional[str] = None
    hermes_profile_dir: Path
    hermes_target_dir: Path


class BotDiscovery(BaseModel):
    """Read-only discovery summary for a single bot runtime."""

    bot: BotKind
    detected: bool
    root_dir: Optional[str] = None
    workspace_dir: Optional[str] = None
    details: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class SharedMemoryStep(BaseModel):
    """A single planned, applied, skipped, unchanged, or failed operation."""

    bot: Optional[str] = None
    action: ActionStatus
    target: str
    message: str
    backup_path: Optional[str] = None


class SharedMemoryReport(BaseModel):
    """Aggregate result for setup or rollback operations."""

    ok: bool
    dry_run: bool = False
    shared_dir: str
    memory_dir: str
    timestamp: str
    steps: list[SharedMemoryStep] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    follow_up_commands: list[str] = Field(default_factory=list)


class CheckResult(BaseModel):
    """Single validation check outcome."""

    name: str
    ok: bool
    bot: Optional[str] = None
    message: str
    detail: Optional[str] = None


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _backup_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _default_shared_dir() -> Path:
    env_dir = os.environ.get("PAB_SHARED_MEMORY_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".local" / "share" / "ai-shared").resolve()


def _default_orca_dir() -> Optional[Path]:
    """Locate the Orca bot directory when --orca-dir is not supplied.

    Orca stores one directory per bot under ~/.orca/bots/<name>/. A directory
    qualifies as an Orca bot dir when it carries bot.json. When several bots
    exist, prefer the one whose memory/ symlink already resolves to the shared
    memory root so discovery reports the wired-up bot rather than an arbitrary
    sibling.
    """
    env_dir = os.environ.get("PAB_ORCA_DIR", "").strip()
    if env_dir:
        candidate = Path(env_dir).expanduser()
        return candidate.resolve() if candidate.exists() else None

    bots_root = Path.home() / ".orca" / "bots"
    if not bots_root.is_dir():
        return None

    bot_dirs = sorted(
        (d for d in bots_root.iterdir() if d.is_dir() and (d / "bot.json").is_file()),
        key=lambda d: d.name,
    )
    if not bot_dirs:
        return None

    shared_root = _default_shared_dir() / "memory"
    for bot_dir in bot_dirs:
        mem_link = bot_dir / "memory"
        if mem_link.is_symlink() and mem_link.resolve() == shared_root.resolve():
            return bot_dir.resolve()
    return bot_dirs[0].resolve()


def _atomic_write_text(
    path: Path,
    content: str,
    preserve_mode_from: Optional[Path] = None,
) -> None:
    """Atomically write UTF-8 text via temp file in the same directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode: Optional[int] = None
    mode_source = preserve_mode_from if preserve_mode_from is not None else (path if path.exists() else None)
    if mode_source is not None and mode_source.exists():
        mode = stat.S_IMODE(mode_source.stat().st_mode)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        else:
            os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _backup_file(path: Path, ts: str) -> Path:
    """Create a timestamped backup copy preserving metadata and permissions."""
    candidate = path.with_name(f"{path.name}.backup.{ts}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.backup.{ts}.{counter}")
        counter += 1
    shutil.copy2(path, candidate)
    return candidate


def _unique_dir_backup_path(path: Path, ts: str) -> Path:
    candidate = path.with_name(f"{path.name}.backup.{ts}")
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = path.with_name(f"{path.name}.backup.{ts}.{counter}")
        counter += 1
    return candidate


def _extract_entry_path(entry: Any) -> Optional[str]:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and isinstance(entry.get("path"), str):
        return entry["path"]
    return None


def _resolve_raw_path(raw: str, base_dir: Optional[Path] = None) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute() and base_dir is not None:
        p = base_dir / p
    return p.resolve()


def _is_symlink_path(raw: str, base_dir: Optional[Path] = None) -> bool:
    p = Path(raw).expanduser()
    if not p.is_absolute() and base_dir is not None:
        p = base_dir / p
    return p.is_symlink()


def _read_json_dict(path: Path) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Read JSON object from path; returns (data, error_message)."""
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return None, f"Invalid JSON in {path}: {exc}"
    except OSError as exc:
        return None, f"Unable to read {path}: {exc}"
    if not isinstance(parsed, dict):
        return None, f"Expected JSON object in {path}, got {type(parsed).__name__}"
    return parsed, None


def merge_openclaw_extra_paths(
    config_data: dict[str, Any],
    memory_dir: Path,
    evergreen: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Merge resolved memory_dir into OpenClaw memory.search.extraPaths without mutating input."""
    updated = copy.deepcopy(config_data)
    target_resolved = memory_dir.expanduser().resolve()
    target_str = str(target_resolved)

    memory_section = updated.get("memory")
    if memory_section is None:
        memory_section = {}
        updated["memory"] = memory_section
    elif not isinstance(memory_section, dict):
        raise ValueError("openclaw.json key 'memory' must be an object")

    memory_search = memory_section.get("search")
    if memory_search is None:
        memory_search = {}
        memory_section["search"] = memory_search
    elif not isinstance(memory_search, dict):
        raise ValueError("openclaw.json key 'memory.search' must be an object")

    raw_extra = memory_search.get("extraPaths")
    if raw_extra is None:
        existing_entries: list[Any] = []
    elif isinstance(raw_extra, list):
        existing_entries = raw_extra
    else:
        raise ValueError("openclaw.json key 'memory.search.extraPaths' must be a list")

    deduped: list[Any] = []
    seen_resolved: set[Path] = set()
    found_target = False
    changed = raw_extra is None

    for entry in existing_entries:
        entry_path = _extract_entry_path(entry)
        if entry_path is None:
            deduped.append(entry)
            continue

        resolved = _resolve_raw_path(entry_path)
        if resolved in seen_resolved:
            changed = True
            continue
        seen_resolved.add(resolved)

        if resolved == target_resolved:
            found_target = True
            if isinstance(entry, dict):
                normalized = dict(entry)
                if normalized.get("path") != target_str:
                    normalized["path"] = target_str
                    changed = True
                if evergreen and normalized.get("evergreen") is not True:
                    normalized["evergreen"] = True
                    changed = True
                deduped.append(normalized)
            else:
                if evergreen:
                    deduped.append({"path": target_str, "evergreen": True})
                    changed = True
                else:
                    if entry != target_str:
                        changed = True
                    deduped.append(target_str)
        else:
            deduped.append(entry)

    if not found_target:
        deduped.append({"path": target_str, "evergreen": True} if evergreen else target_str)
        changed = True

    if changed:
        memory_search["extraPaths"] = deduped
        return updated, True
    return copy.deepcopy(config_data), False


def upsert_policy_block(existing_text: str, block_body: str) -> tuple[str, bool]:
    """Insert or replace the PAB managed policy block wrapped in BEGIN/END markers."""
    managed = f"{POLICY_MARKER_BEGIN}\n{block_body.strip()}\n{POLICY_MARKER_END}"
    begin_idx = existing_text.find(POLICY_MARKER_BEGIN)
    end_idx = existing_text.find(POLICY_MARKER_END)

    if begin_idx != -1 and end_idx != -1 and begin_idx < end_idx:
        end_pos = end_idx + len(POLICY_MARKER_END)
        updated = existing_text[:begin_idx] + managed + existing_text[end_pos:]
        return updated, updated != existing_text

    if not existing_text.strip():
        return f"{managed}\n", True

    updated = f"{existing_text.rstrip()}\n\n{managed}\n"
    return updated, True


def render_shared_policy(memory_dir: Path) -> str:
    resolved = memory_dir.resolve()
    subdirs = ", ".join(f"`{d}/`" for d in SHARED_SUBDIRS)
    return (
        "## Shared Memory Policy (Orca / OpenClaw / Hermes)\n\n"
        f"- Canonical root: `{resolved}`\n"
        f"- Categories: {subdirs}\n"
        "- Never store API keys, tokens, passwords, private keys, or `.env` values in shared memory.\n"
        "- Append structured entries with `pab memory shared append` so concurrent writes stay flock-serialized.\n"
        "- Treat cross-bot notes tagged `UNVERIFIED` as claims to check before acting on them.\n"
        "- Keep OpenClaw `workspace/memory` and Hermes `memories/` local (never symlink them into this root)."
    )


def render_bot_protocol(bot: BotKind, memory_dir: Path) -> str:
    resolved = memory_dir.resolve()
    if bot == "openclaw":
        access = (
            f"- OpenClaw indexes `{resolved}` via `memory.search.extraPaths` (non-symlink path, `evergreen: true`).\n"
            "- Do NOT symlink `workspace/memory` to the shared root."
        )
    elif bot == "hermes":
        access = (
            f"- Read and write shared entries directly under `{resolved}`.\n"
            "- Do NOT symlink Hermes `memories/` and do NOT expose or modify `.env`."
        )
    else:
        access = f"- Orca reads and writes `{resolved}` through its linked `memory/` directory."

    return (
        f"## Shared Memory Protocol ({bot})\n\n"
        f"- Shared memory root: `{resolved}`\n"
        f"{access}\n"
        "- Prefer `pab memory shared append --bot "
        f"{bot} --category <journal|projects|decisions|knowledge|tasks> --file <name> --content <text>`.\n"
        "- Never write secrets or credentials to shared memory. Tag unconfirmed cross-bot findings with `--unverified`."
    )


def render_shared_readme(memory_dir: Path) -> str:
    resolved = memory_dir.resolve()
    subdir_lines = "\n".join(f"- `memory/{d}/`" for d in SHARED_SUBDIRS)
    return (
        "# Shared AI Memory\n\n"
        f"Canonical host-level memory root managed by `pab memory shared`: `{resolved}`\n\n"
        "## Structure\n\n"
        "- `memory/MEMORY.md`: evergreen curated notes\n"
        f"{subdir_lines}\n\n"
        "## Safety Rules\n\n"
        "- Do not store secrets, tokens, passwords, or `.env` values.\n"
        "- Use `pab memory shared append` for concurrent-safe appends.\n"
        "- Roll back the latest setup run anytime with `pab memory shared rollback` (canonical `memory/` data is preserved).\n"
    )


def _parse_bots(bots: Optional[Sequence[str] | str]) -> tuple[BotKind, ...]:
    if bots is None:
        return ALL_BOTS
    if isinstance(bots, str):
        raw = [part.strip().lower() for part in bots.split(",") if part.strip()]
        if not raw or raw == ["all"]:
            return ALL_BOTS
    else:
        raw = [str(part).strip().lower() for part in bots if str(part).strip()]
        if not raw:
            return ALL_BOTS
        if "all" in raw:
            return ALL_BOTS

    selected: list[BotKind] = []
    for item in raw:
        if item not in ALL_BOTS:
            raise ValueError(f"Unknown bot '{item}'. Expected one of: {', '.join(ALL_BOTS)}, all")
        if item not in selected:
            selected.append(item)  # type: ignore[arg-type]
    return tuple(selected)


def resolve_shared_paths(
    shared_dir: Optional[Path] = None,
    orca_dir: Optional[Path] = None,
    openclaw_home: Optional[Path] = None,
    openclaw_workspace: Optional[Path] = None,
    hermes_home: Optional[Path] = None,
    hermes_profile: Optional[str] = None,
    hermes_workspace: Optional[Path] = None,
) -> SharedMemoryPaths:
    """Resolve canonical shared memory and per-bot filesystem paths."""
    resolved_shared = (
        Path(shared_dir).expanduser().resolve() if shared_dir is not None else _default_shared_dir()
    )
    resolved_openclaw_home = (
        Path(openclaw_home).expanduser().resolve()
        if openclaw_home is not None
        else get_openclaw_home()
    )

    if openclaw_workspace is not None:
        resolved_openclaw_workspace = Path(openclaw_workspace).expanduser().resolve()
    else:
        resolved_openclaw_workspace = resolved_openclaw_home / "workspace"
        cfg_path = resolved_openclaw_home / "openclaw.json"
        if cfg_path.is_file():
            cfg_data, err = _read_json_dict(cfg_path)
            if err is None and cfg_data is not None:
                ws = (
                    cfg_data.get("agents", {})
                    .get("defaults", {})
                    .get("workspace")
                    if isinstance(cfg_data.get("agents"), dict)
                    and isinstance(cfg_data.get("agents", {}).get("defaults"), dict)
                    else None
                )
                if isinstance(ws, str) and ws.strip():
                    resolved_openclaw_workspace = _resolve_raw_path(ws.strip(), base_dir=resolved_openclaw_home)

    resolved_orca_dir = (
        Path(orca_dir).expanduser().resolve() if orca_dir is not None else _default_orca_dir()
    )

    if hermes_home is not None:
        resolved_hermes_home = Path(hermes_home).expanduser().resolve()
    else:
        env_hermes = os.environ.get("HERMES_HOME", "").strip()
        resolved_hermes_home = (
            Path(env_hermes).expanduser().resolve()
            if env_hermes
            else (Path.home() / ".hermes").resolve()
        )

    norm_profile = hermes_profile.strip() if hermes_profile and hermes_profile.strip() else None
    if norm_profile and norm_profile != "default":
        resolved_hermes_profile_dir = resolved_hermes_home / "profiles" / norm_profile
    else:
        resolved_hermes_profile_dir = resolved_hermes_home

    resolved_hermes_target_dir = (
        Path(hermes_workspace).expanduser().resolve()
        if hermes_workspace is not None
        else resolved_hermes_profile_dir
    )

    return SharedMemoryPaths(
        shared_dir=resolved_shared,
        memory_root=resolved_shared / "memory",
        orca_dir=resolved_orca_dir,
        openclaw_home=resolved_openclaw_home,
        openclaw_workspace=resolved_openclaw_workspace,
        hermes_home=resolved_hermes_home,
        hermes_profile=norm_profile,
        hermes_profile_dir=resolved_hermes_profile_dir,
        hermes_target_dir=resolved_hermes_target_dir,
    )


def _path_kind(path: Path) -> str:
    if path.is_symlink():
        return "symlink"
    if path.is_dir():
        return "directory"
    if path.is_file():
        return "file"
    return "missing"


def _has_policy_markers(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    begin = text.find(POLICY_MARKER_BEGIN)
    end = text.find(POLICY_MARKER_END)
    return begin != -1 and end != -1 and begin < end


def _load_manifest(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.is_file():
        return {"version": 1, "runs": []}
    data, err = _read_json_dict(manifest_path)
    if err is not None or data is None:
        raise ValueError(err or f"Unable to load manifest at {manifest_path}")
    runs = data.get("runs")
    if not isinstance(runs, list):
        raise ValueError(f"Manifest {manifest_path} has invalid 'runs' field")
    return data


def _save_manifest(manifest_path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(manifest_path, json.dumps(data, indent=2) + "\n")


def _find_openclaw_extra_path_match(
    cfg_data: dict[str, Any],
    memory_root: Path,
) -> tuple[Optional[Any], Optional[str], bool]:
    """Locate an extraPaths entry resolving to memory_root.

    Returns (entry, raw_path, is_symlink).
    """
    memory_section = cfg_data.get("memory")
    memory_search = memory_section.get("search") if isinstance(memory_section, dict) else None
    extra_paths = memory_search.get("extraPaths") if isinstance(memory_search, dict) else None
    if not isinstance(extra_paths, list):
        return None, None, False

    target_resolved = memory_root.resolve()
    for entry in extra_paths:
        raw = _extract_entry_path(entry)
        if raw is None:
            continue
        if _resolve_raw_path(raw) == target_resolved:
            return entry, raw, _is_symlink_path(raw)
    return None, None, False


def discover_bots(paths: SharedMemoryPaths) -> dict[str, Any]:
    """Read-only inspection of shared memory root and Orca/OpenClaw/Hermes state."""
    warnings: list[str] = []
    manifest_path = paths.shared_dir / MANIFEST_FILENAME
    manifest_runs = 0
    if manifest_path.is_file():
        try:
            manifest_runs = len(_load_manifest(manifest_path).get("runs", []))
        except ValueError as exc:
            warnings.append(str(exc))

    shared_info = {
        "exists": paths.shared_dir.exists(),
        "memory_exists": paths.memory_root.is_dir(),
        "subdirs": {d: (paths.memory_root / d).is_dir() for d in SHARED_SUBDIRS},
        "has_memory_md": (paths.memory_root / "MEMORY.md").is_file(),
        "has_agents_md": (paths.shared_dir / "AGENTS.md").is_file(),
        "has_policy_marker": _has_policy_markers(paths.shared_dir / "AGENTS.md"),
        "has_readme_md": (paths.shared_dir / "README.md").is_file(),
        "manifest_runs": manifest_runs,
    }

    # Orca discovery
    orca_warnings: list[str] = []
    orca_detected = bool(paths.orca_dir and paths.orca_dir.exists())
    orca_details: dict[str, Any] = {}
    if paths.orca_dir is not None and orca_detected:
        orca_mem = paths.orca_dir / "memory"
        mem_state = _path_kind(orca_mem)
        symlink_target: Optional[str] = None
        points_to_shared = False
        if mem_state == "symlink":
            symlink_target = os.readlink(orca_mem)
            points_to_shared = orca_mem.resolve() == paths.memory_root.resolve()
        orca_md = paths.orca_dir / "MEMORY.md"
        orca_details = {
            "has_bot_json": (paths.orca_dir / "bot.json").is_file(),
            "memory_state": mem_state,
            "memory_symlink_target": symlink_target,
            "memory_points_to_shared": points_to_shared,
            "has_memory_md": orca_md.exists(),
            "memory_md_is_file": orca_md.is_file() and not orca_md.is_symlink(),
        }
    orca_disc = BotDiscovery(
        bot="orca",
        detected=orca_detected,
        root_dir=str(paths.orca_dir) if paths.orca_dir is not None else None,
        details=orca_details,
        warnings=orca_warnings,
    )

    # OpenClaw discovery (never expose config values or secrets)
    oc_warnings: list[str] = []
    oc_detected = paths.openclaw_home.exists()
    oc_details: dict[str, Any] = {}
    if oc_detected:
        cfg_path = paths.openclaw_home / "openclaw.json"
        has_cfg = cfg_path.is_file()
        cfg_valid = False
        extra_paths_count = 0
        shared_in_extra = False
        shared_extra_is_symlink = False
        if has_cfg:
            cfg_data, cfg_err = _read_json_dict(cfg_path)
            if cfg_err is not None:
                oc_warnings.append(cfg_err)
            elif cfg_data is not None:
                cfg_valid = True
                memory_section = cfg_data.get("memory")
                ms = memory_section.get("search") if isinstance(memory_section, dict) else None
                eps = ms.get("extraPaths") if isinstance(ms, dict) else None
                if isinstance(eps, list):
                    extra_paths_count = len(eps)
                match, _raw, is_sym = _find_openclaw_extra_path_match(cfg_data, paths.memory_root)
                shared_in_extra = match is not None
                shared_extra_is_symlink = is_sym
                if is_sym:
                    oc_warnings.append("OpenClaw extraPaths entry for shared memory is a symlink")

        ws_mem = paths.openclaw_workspace / "memory"
        ws_mem_state = _path_kind(ws_mem)
        ws_mem_is_symlink = ws_mem_state == "symlink"
        if ws_mem_is_symlink:
            oc_warnings.append(
                f"OpenClaw workspace memory ({ws_mem}) is a symlink; builtin engine skips symlinked roots"
            )

        oc_agents = paths.openclaw_workspace / "AGENTS.md"
        oc_details = {
            "has_config": has_cfg,
            "config_valid_json": cfg_valid,
            "workspace_exists": paths.openclaw_workspace.exists(),
            "extra_paths_count": extra_paths_count,
            "shared_in_extra_paths": shared_in_extra,
            "shared_extra_path_is_symlink": shared_extra_is_symlink,
            "workspace_memory_state": ws_mem_state,
            "workspace_memory_is_symlink": ws_mem_is_symlink,
            "has_agents_md": oc_agents.is_file(),
            "has_policy_marker": _has_policy_markers(oc_agents),
        }
    oc_disc = BotDiscovery(
        bot="openclaw",
        detected=oc_detected,
        root_dir=str(paths.openclaw_home),
        workspace_dir=str(paths.openclaw_workspace),
        details=oc_details,
        warnings=oc_warnings,
    )

    # Hermes discovery (existence check ONLY for .env; never read its contents)
    hermes_warnings: list[str] = []
    hermes_detected = paths.hermes_home.exists()
    hermes_details: dict[str, Any] = {}
    if hermes_detected:
        env_path = paths.hermes_home / ".env"
        memories_dir = paths.hermes_profile_dir / "memories"
        memories_state = _path_kind(memories_dir)
        memories_is_symlink = memories_state == "symlink"
        if memories_is_symlink:
            hermes_warnings.append(f"Hermes memories directory ({memories_dir}) is a symlink")

        profiles_dir = paths.hermes_home / "profiles"
        profiles: list[str] = []
        if profiles_dir.is_dir():
            profiles = sorted(p.name for p in profiles_dir.iterdir() if p.is_dir())

        hermes_agents = paths.hermes_target_dir / "AGENTS.md"
        hermes_details = {
            "has_env_file": env_path.exists(),
            "memories_state": memories_state,
            "memories_is_symlink": memories_is_symlink,
            "profiles": profiles,
            "active_profile": paths.hermes_profile or "default",
            "profile_dir": str(paths.hermes_profile_dir),
            "target_dir_exists": paths.hermes_target_dir.exists(),
            "has_agents_md": hermes_agents.is_file(),
            "has_policy_marker": _has_policy_markers(hermes_agents),
        }
    hermes_disc = BotDiscovery(
        bot="hermes",
        detected=hermes_detected,
        root_dir=str(paths.hermes_home),
        workspace_dir=str(paths.hermes_target_dir),
        details=hermes_details,
        warnings=hermes_warnings,
    )

    for disc in (orca_disc, oc_disc, hermes_disc):
        warnings.extend(disc.warnings)

    return {
        "shared_dir": str(paths.shared_dir),
        "memory_dir": str(paths.memory_root),
        "shared": shared_info,
        "bots": {
            "orca": orca_disc.model_dump(mode="json"),
            "openclaw": oc_disc.model_dump(mode="json"),
            "hermes": hermes_disc.model_dump(mode="json"),
        },
        "warnings": warnings,
    }


def _copy_missing_tree(src_root: Path, dst_root: Path, dry_run: bool) -> int:
    """Copy regular files from src_root to dst_root without overwriting existing files."""
    copied = 0
    for root, dirs, files in os.walk(src_root, followlinks=False):
        rel = Path(root).relative_to(src_root)
        # Do not descend into symlinked subdirectories
        dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
        for fname in files:
            src_file = Path(root) / fname
            if src_file.is_symlink() or not src_file.is_file():
                continue
            dst_file = dst_root / rel / fname
            if dst_file.exists() or dst_file.is_symlink():
                continue
            if not dry_run:
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
            copied += 1
    return copied


def setup_shared_memory(
    paths: SharedMemoryPaths,
    bots: Sequence[str] | str = ALL_BOTS,
    force: bool = False,
    dry_run: bool = False,
) -> SharedMemoryReport:
    """Idempotently initialize shared memory and configure selected bots."""
    selected = _parse_bots(bots)
    ts = _backup_timestamp()
    steps: list[SharedMemoryStep] = []
    warnings: list[str] = []
    follow_up: list[str] = []
    manifest_actions: list[dict[str, Any]] = []

    def _upsert_md_file(bot: Optional[str], target: Path, body: str) -> None:
        existing = target.read_text(encoding="utf-8") if target.is_file() else ""
        updated, changed = upsert_policy_block(existing, body)
        if not changed:
            steps.append(SharedMemoryStep(bot=bot, action="unchanged", target=str(target), message="Policy block already up to date"))
            return
        if dry_run:
            steps.append(SharedMemoryStep(bot=bot, action="planned", target=str(target), message="Would upsert managed policy block"))
            return
        backup_str: Optional[str] = None
        if target.is_file():
            backup_path = _backup_file(target, ts)
            backup_str = str(backup_path)
            manifest_actions.append({"kind": "file_restore", "path": str(target), "backup_path": backup_str})
            _atomic_write_text(target, updated, preserve_mode_from=target)
        else:
            manifest_actions.append({"kind": "file_created", "path": str(target)})
            _atomic_write_text(target, updated)
        steps.append(
            SharedMemoryStep(
                bot=bot,
                action="applied",
                target=str(target),
                message="Upserted managed policy block",
                backup_path=backup_str,
            )
        )

    # 1. Canonical shared directory and subdirs
    for subdir in SHARED_SUBDIRS:
        dpath = paths.memory_root / subdir
        if dpath.is_dir():
            steps.append(SharedMemoryStep(bot=None, action="unchanged", target=str(dpath), message="Directory exists"))
        elif dry_run:
            steps.append(SharedMemoryStep(bot=None, action="planned", target=str(dpath), message="Would create directory"))
        else:
            dpath.mkdir(parents=True, exist_ok=True)
            steps.append(SharedMemoryStep(bot=None, action="applied", target=str(dpath), message="Created directory"))

    # Seed canonical MEMORY.md from Orca MEMORY.md if canonical is missing/empty
    canonical_md = paths.memory_root / "MEMORY.md"
    canonical_md_has_content = canonical_md.is_file() and bool(canonical_md.read_text(encoding="utf-8").strip())
    orca_seed_source: Optional[Path] = None
    if (
        "orca" in selected
        and paths.orca_dir is not None
        and paths.orca_dir.exists()
        and not canonical_md_has_content
    ):
        candidate = paths.orca_dir / "MEMORY.md"
        if candidate.is_file() and not candidate.is_symlink():
            if candidate.read_text(encoding="utf-8").strip():
                orca_seed_source = candidate

    if orca_seed_source is not None:
        if dry_run:
            steps.append(
                SharedMemoryStep(
                    bot="orca",
                    action="planned",
                    target=str(canonical_md),
                    message=f"Would seed canonical MEMORY.md from {orca_seed_source}",
                )
            )
        else:
            paths.memory_root.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(canonical_md, orca_seed_source.read_text(encoding="utf-8"))
            steps.append(
                SharedMemoryStep(
                    bot="orca",
                    action="applied",
                    target=str(canonical_md),
                    message=f"Seeded canonical MEMORY.md from {orca_seed_source}",
                )
            )
    elif canonical_md.is_file():
        steps.append(SharedMemoryStep(bot=None, action="unchanged", target=str(canonical_md), message="MEMORY.md exists"))
    elif dry_run:
        steps.append(SharedMemoryStep(bot=None, action="planned", target=str(canonical_md), message="Would create MEMORY.md"))
    else:
        paths.memory_root.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(canonical_md, "# Shared Memory\n\nEvergreen cross-bot memory notes.\n")
        steps.append(SharedMemoryStep(bot=None, action="applied", target=str(canonical_md), message="Created MEMORY.md"))

    # Shared AGENTS.md and README.md
    _upsert_md_file(None, paths.shared_dir / "AGENTS.md", render_shared_policy(paths.memory_root))

    readme_path = paths.shared_dir / "README.md"
    if readme_path.is_file():
        steps.append(SharedMemoryStep(bot=None, action="unchanged", target=str(readme_path), message="README.md exists"))
    elif dry_run:
        steps.append(SharedMemoryStep(bot=None, action="planned", target=str(readme_path), message="Would create README.md"))
    else:
        manifest_actions.append({"kind": "file_created", "path": str(readme_path)})
        _atomic_write_text(readme_path, render_shared_readme(paths.memory_root))
        steps.append(SharedMemoryStep(bot=None, action="applied", target=str(readme_path), message="Created README.md"))

    # 2. Orca setup
    if "orca" in selected:
        if paths.orca_dir is None:
            steps.append(SharedMemoryStep(bot="orca", action="skipped", target="", message="--orca-dir not provided"))
        elif not paths.orca_dir.exists():
            steps.append(SharedMemoryStep(bot="orca", action="skipped", target=str(paths.orca_dir), message="Orca directory does not exist"))
        else:
            orca_mem = paths.orca_dir / "memory"
            target_resolved = paths.memory_root.resolve()
            if orca_mem.is_symlink():
                current_target = os.readlink(orca_mem)
                if orca_mem.resolve() == target_resolved:
                    steps.append(SharedMemoryStep(bot="orca", action="unchanged", target=str(orca_mem), message="Symlink already points to shared memory"))
                elif not force:
                    steps.append(
                        SharedMemoryStep(
                            bot="orca",
                            action="error",
                            target=str(orca_mem),
                            message=f"Symlink points to '{current_target}'; use --force to replace",
                        )
                    )
                elif dry_run:
                    steps.append(
                        SharedMemoryStep(
                            bot="orca",
                            action="planned",
                            target=str(orca_mem),
                            message=f"Would replace symlink '{current_target}' -> '{target_resolved}'",
                        )
                    )
                else:
                    orca_mem.unlink()
                    os.symlink(target_resolved, orca_mem)
                    manifest_actions.append(
                        {"kind": "symlink_replaced", "path": str(orca_mem), "previous_target": current_target}
                    )
                    steps.append(
                        SharedMemoryStep(
                            bot="orca",
                            action="applied",
                            target=str(orca_mem),
                            message=f"Replaced symlink -> {target_resolved}",
                        )
                    )
            elif orca_mem.is_dir():
                copied = _copy_missing_tree(orca_mem, paths.memory_root, dry_run=dry_run)
                if dry_run:
                    steps.append(
                        SharedMemoryStep(
                            bot="orca",
                            action="planned",
                            target=str(orca_mem),
                            message=f"Would copy {copied} missing file(s), back up directory, and symlink to {target_resolved}",
                        )
                    )
                else:
                    backup_dir = _unique_dir_backup_path(orca_mem, ts)
                    shutil.move(str(orca_mem), str(backup_dir))
                    os.symlink(target_resolved, orca_mem)
                    manifest_actions.append(
                        {"kind": "dir_migrated_to_symlink", "path": str(orca_mem), "backup_path": str(backup_dir)}
                    )
                    steps.append(
                        SharedMemoryStep(
                            bot="orca",
                            action="applied",
                            target=str(orca_mem),
                            message=f"Migrated directory ({copied} file(s) copied) and symlinked -> {target_resolved}",
                            backup_path=str(backup_dir),
                        )
                    )
            elif orca_mem.exists():
                steps.append(
                    SharedMemoryStep(
                        bot="orca",
                        action="error",
                        target=str(orca_mem),
                        message="Existing path is a regular file; refusing to replace",
                    )
                )
            elif dry_run:
                steps.append(
                    SharedMemoryStep(
                        bot="orca",
                        action="planned",
                        target=str(orca_mem),
                        message=f"Would create symlink -> {target_resolved}",
                    )
                )
            else:
                os.symlink(target_resolved, orca_mem)
                manifest_actions.append({"kind": "symlink_created", "path": str(orca_mem)})
                steps.append(
                    SharedMemoryStep(
                        bot="orca",
                        action="applied",
                        target=str(orca_mem),
                        message=f"Created symlink -> {target_resolved}",
                    )
                )

    # 3. OpenClaw setup
    if "openclaw" in selected:
        if not paths.openclaw_home.exists():
            steps.append(
                SharedMemoryStep(
                    bot="openclaw",
                    action="skipped",
                    target=str(paths.openclaw_home),
                    message="OpenClaw home does not exist",
                )
            )
        else:
            ws_mem = paths.openclaw_workspace / "memory"
            if ws_mem.is_symlink():
                warnings.append(
                    f"OpenClaw workspace memory ({ws_mem}) is a symlink; refusing to modify it. Builtin engine skips symlinked roots."
                )

            cfg_path = paths.openclaw_home / "openclaw.json"
            raw_cfg: dict[str, Any] = {}
            cfg_error: Optional[str] = None
            if cfg_path.exists():
                parsed, err = _read_json_dict(cfg_path)
                if err is not None:
                    cfg_error = err
                elif parsed is not None:
                    raw_cfg = parsed

            if cfg_error is not None:
                steps.append(
                    SharedMemoryStep(
                        bot="openclaw",
                        action="error",
                        target=str(cfg_path),
                        message=f"{cfg_error} (refusing to overwrite)",
                    )
                )
            else:
                try:
                    updated_cfg, cfg_changed = merge_openclaw_extra_paths(
                        raw_cfg, paths.memory_root, evergreen=True
                    )
                except ValueError as exc:
                    steps.append(
                        SharedMemoryStep(
                            bot="openclaw",
                            action="error",
                            target=str(cfg_path),
                            message=str(exc),
                        )
                    )
                else:
                    if not cfg_changed:
                        steps.append(
                            SharedMemoryStep(
                                bot="openclaw",
                                action="unchanged",
                                target=str(cfg_path),
                                message="extraPaths already contains resolved shared memory root",
                            )
                        )
                    elif dry_run:
                        steps.append(
                            SharedMemoryStep(
                                bot="openclaw",
                                action="planned",
                                target=str(cfg_path),
                                message="Would merge resolved shared memory root into memory.search.extraPaths",
                            )
                        )
                    else:
                        backup_str = None
                        if cfg_path.exists():
                            backup_path = _backup_file(cfg_path, ts)
                            backup_str = str(backup_path)
                            manifest_actions.append(
                                {"kind": "file_restore", "path": str(cfg_path), "backup_path": backup_str}
                            )
                            _atomic_write_text(
                                cfg_path,
                                json.dumps(updated_cfg, indent=2) + "\n",
                                preserve_mode_from=cfg_path,
                            )
                        else:
                            manifest_actions.append({"kind": "file_created", "path": str(cfg_path)})
                            _atomic_write_text(cfg_path, json.dumps(updated_cfg, indent=2) + "\n")
                        steps.append(
                            SharedMemoryStep(
                                bot="openclaw",
                                action="applied",
                                target=str(cfg_path),
                                message="Merged resolved shared memory root into memory.search.extraPaths",
                                backup_path=backup_str,
                            )
                        )
                        follow_up.extend(["openclaw gateway restart", "openclaw memory index --force"])

            _upsert_md_file(
                "openclaw",
                paths.openclaw_workspace / "AGENTS.md",
                render_bot_protocol("openclaw", paths.memory_root),
            )

    # 4. Hermes setup (never touch .env, never symlink memories/)
    if "hermes" in selected:
        if not paths.hermes_home.exists():
            steps.append(
                SharedMemoryStep(
                    bot="hermes",
                    action="skipped",
                    target=str(paths.hermes_home),
                    message="Hermes home does not exist",
                )
            )
        else:
            hermes_memories = paths.hermes_profile_dir / "memories"
            if hermes_memories.is_symlink():
                warnings.append(
                    f"Hermes memories directory ({hermes_memories}) is a symlink; refusing to modify it."
                )
            _upsert_md_file(
                "hermes",
                paths.hermes_target_dir / "AGENTS.md",
                render_bot_protocol("hermes", paths.memory_root),
            )

    # Persist manifest when reversible actions occurred
    if not dry_run and manifest_actions:
        manifest_path = paths.shared_dir / MANIFEST_FILENAME
        try:
            manifest = _load_manifest(manifest_path)
        except ValueError as exc:
            steps.append(
                SharedMemoryStep(
                    bot=None,
                    action="error",
                    target=str(manifest_path),
                    message=f"Could not update manifest: {exc}",
                )
            )
        else:
            manifest["runs"].append(
                {
                    "id": ts,
                    "timestamp": _utc_iso(),
                    "actions": manifest_actions,
                }
            )
            _save_manifest(manifest_path, manifest)

    ok = all(step.action != "error" for step in steps)
    return SharedMemoryReport(
        ok=ok,
        dry_run=dry_run,
        shared_dir=str(paths.shared_dir),
        memory_dir=str(paths.memory_root),
        timestamp=_utc_iso(),
        steps=steps,
        warnings=warnings,
        follow_up_commands=follow_up if not dry_run else [],
    )


def append_shared_entry(
    paths: SharedMemoryPaths,
    bot: BotKind,
    category: SharedCategory,
    filename: str,
    content: str,
    author: Optional[str] = None,
    unverified: bool = False,
) -> Path:
    """Safely append a secret-redacted entry to a canonical shared memory file."""
    if bot not in ALL_BOTS:
        raise ValueError(f"Unknown bot '{bot}'. Expected one of: {', '.join(ALL_BOTS)}")
    if category not in SHARED_SUBDIRS:
        raise ValueError(f"Unknown category '{category}'. Expected one of: {', '.join(SHARED_SUBDIRS)}")
    if not filename or "\x00" in filename:
        raise ValueError("Invalid filename")
    raw_name = Path(filename)
    if raw_name.is_absolute():
        raise ValueError(f"Path traversal detected: {filename} must be relative")

    cat_dir = (paths.memory_root / category).resolve()
    target = validate_safe_path(cat_dir / raw_name, cat_dir)
    if target == cat_dir:
        raise ValueError("Target filename must refer to a file inside the category directory")

    cat_dir.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)

    safe_content = redact_secrets(content).rstrip()
    meta_parts = [f"bot={bot}"]
    if author:
        meta_parts.append(f"author={redact_secrets(author).strip()}")
    header = f"## {_utc_iso()} [{' '.join(meta_parts)}]"
    if unverified:
        header += " [UNVERIFIED]"
    entry = f"{header}\n\n{safe_content}\n"

    locks_dir = paths.shared_dir / LOCKS_DIRNAME
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_key = hashlib.sha256(str(target).encode("utf-8")).hexdigest()
    lock_path = locks_dir / f"{lock_key}.lock"

    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            existing = target.read_text(encoding="utf-8") if target.is_file() else ""
            if existing.strip():
                updated = f"{existing.rstrip()}\n\n{entry}"
            else:
                updated = entry
            _atomic_write_text(
                target,
                updated,
                preserve_mode_from=target if target.is_file() else None,
            )
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    return target


def check_shared_memory(
    paths: SharedMemoryPaths,
    bots: Optional[Sequence[str] | str] = None,
    verify_writes: bool = False,
) -> dict[str, Any]:
    """Validate canonical shared memory layout and per-bot invariants."""
    explicit_bots = bots is not None
    selected = _parse_bots(bots)
    checks: list[CheckResult] = []
    warnings: list[str] = []

    # Canonical checks
    missing_subdirs = [d for d in SHARED_SUBDIRS if not (paths.memory_root / d).is_dir()]
    checks.append(
        CheckResult(
            name="shared.structure",
            ok=paths.memory_root.is_dir() and not missing_subdirs,
            message="Canonical directory structure valid"
            if paths.memory_root.is_dir() and not missing_subdirs
            else f"Missing directories: {', '.join(missing_subdirs) if missing_subdirs else paths.memory_root}",
        )
    )
    mem_md = paths.memory_root / "MEMORY.md"
    checks.append(
        CheckResult(
            name="shared.memory_md",
            ok=mem_md.is_file(),
            message="MEMORY.md present" if mem_md.is_file() else f"Missing {mem_md}",
        )
    )
    shared_agents = paths.shared_dir / "AGENTS.md"
    checks.append(
        CheckResult(
            name="shared.agents_md",
            ok=_has_policy_markers(shared_agents),
            message="Shared AGENTS.md policy block present"
            if _has_policy_markers(shared_agents)
            else f"Missing managed policy block in {shared_agents}",
        )
    )

    # Orca checks
    if "orca" in selected and (paths.orca_dir is not None or explicit_bots):
        if paths.orca_dir is None:
            checks.append(
                CheckResult(
                    name="orca.dir_configured",
                    ok=False,
                    bot="orca",
                    message="Orca directory not configured (--orca-dir)",
                )
            )
        else:
            orca_mem = paths.orca_dir / "memory"
            is_sym = orca_mem.is_symlink()
            points_ok = is_sym and orca_mem.resolve() == paths.memory_root.resolve()
            checks.append(
                CheckResult(
                    name="orca.memory_symlink",
                    ok=points_ok,
                    bot="orca",
                    message="Orca memory symlink points to shared memory"
                    if points_ok
                    else f"Expected {orca_mem} to be symlink -> {paths.memory_root.resolve()}",
                )
            )

    # OpenClaw checks
    if "openclaw" in selected and (paths.openclaw_home.exists() or explicit_bots):
        cfg_path = paths.openclaw_home / "openclaw.json"
        if not cfg_path.is_file():
            checks.append(
                CheckResult(
                    name="openclaw.config",
                    ok=False,
                    bot="openclaw",
                    message=f"Missing {cfg_path}",
                )
            )
            checks.append(
                CheckResult(
                    name="openclaw.extra_paths",
                    ok=False,
                    bot="openclaw",
                    message="Cannot verify extraPaths without openclaw.json",
                )
            )
        else:
            cfg_data, cfg_err = _read_json_dict(cfg_path)
            if cfg_err is not None or cfg_data is None:
                checks.append(
                    CheckResult(
                        name="openclaw.config",
                        ok=False,
                        bot="openclaw",
                        message=cfg_err or f"Invalid config at {cfg_path}",
                    )
                )
                checks.append(
                    CheckResult(
                        name="openclaw.extra_paths",
                        ok=False,
                        bot="openclaw",
                        message="Cannot verify extraPaths due to invalid openclaw.json",
                    )
                )
            else:
                checks.append(
                    CheckResult(
                        name="openclaw.config",
                        ok=True,
                        bot="openclaw",
                        message="openclaw.json is valid JSON",
                    )
                )
                match, raw_path, is_sym = _find_openclaw_extra_path_match(cfg_data, paths.memory_root)
                extra_ok = match is not None and not is_sym
                if match is None:
                    extra_msg = f"Shared memory root {paths.memory_root.resolve()} missing from extraPaths"
                elif is_sym:
                    extra_msg = f"extraPaths entry '{raw_path}' is a symlink; OpenClaw skips symlinked roots"
                    warnings.append(extra_msg)
                else:
                    extra_msg = "extraPaths contains resolved non-symlink shared memory root"
                checks.append(
                    CheckResult(
                        name="openclaw.extra_paths",
                        ok=extra_ok,
                        bot="openclaw",
                        message=extra_msg,
                    )
                )

        ws_mem = paths.openclaw_workspace / "memory"
        ws_mem_is_sym = ws_mem.is_symlink()
        if ws_mem_is_sym:
            warnings.append(f"OpenClaw workspace memory ({ws_mem}) is a symlink")
        checks.append(
            CheckResult(
                name="openclaw.workspace_memory_local",
                ok=not ws_mem_is_sym,
                bot="openclaw",
                message="OpenClaw workspace/memory is local (not a symlink)"
                if not ws_mem_is_sym
                else f"OpenClaw workspace/memory ({ws_mem}) must not be a symlink",
            )
        )

        oc_agents = paths.openclaw_workspace / "AGENTS.md"
        oc_agents_ok = _has_policy_markers(oc_agents)
        checks.append(
            CheckResult(
                name="openclaw.agents_md",
                ok=oc_agents_ok,
                bot="openclaw",
                message="OpenClaw AGENTS.md policy block present"
                if oc_agents_ok
                else f"Missing managed policy block in {oc_agents}",
            )
        )

    # Hermes checks
    if "hermes" in selected and (paths.hermes_home.exists() or explicit_bots):
        hermes_memories = paths.hermes_profile_dir / "memories"
        memories_is_sym = hermes_memories.is_symlink()
        if memories_is_sym:
            warnings.append(f"Hermes memories directory ({hermes_memories}) is a symlink")
        checks.append(
            CheckResult(
                name="hermes.memories_not_symlink",
                ok=not memories_is_sym,
                bot="hermes",
                message="Hermes memories/ is not a symlink"
                if not memories_is_sym
                else f"Hermes memories/ ({hermes_memories}) must not be a symlink",
            )
        )

        hermes_agents = paths.hermes_target_dir / "AGENTS.md"
        hermes_agents_ok = _has_policy_markers(hermes_agents)
        checks.append(
            CheckResult(
                name="hermes.agents_md",
                ok=hermes_agents_ok,
                bot="hermes",
                message="Hermes AGENTS.md policy block present"
                if hermes_agents_ok
                else f"Missing managed policy block in {hermes_agents}",
            )
        )

    # Optional write verification probe
    if verify_writes:
        probe_name = f".pab-verify-{uuid.uuid4().hex}.md"
        probe_path = paths.memory_root / "journal" / probe_name
        marker_a = f"probe-a-{uuid.uuid4().hex}"
        marker_b = f"probe-b-{uuid.uuid4().hex}"
        errors: list[str] = []
        try:
            def _writer(marker: str) -> None:
                try:
                    append_shared_entry(paths, "openclaw", "journal", probe_name, marker)
                except Exception as exc:
                    errors.append(str(exc))

            t1 = threading.Thread(target=_writer, args=(marker_a,))
            t2 = threading.Thread(target=_writer, args=(marker_b,))
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            if errors:
                checks.append(
                    CheckResult(
                        name="shared.verify_writes",
                        ok=False,
                        message=f"Probe write failed: {'; '.join(errors)}",
                    )
                )
            else:
                direct_text = probe_path.read_text(encoding="utf-8") if probe_path.is_file() else ""
                ok_direct = marker_a in direct_text and marker_b in direct_text
                ok_orca = True
                if paths.orca_dir is not None and (paths.orca_dir / "memory").is_symlink():
                    orca_probe = paths.orca_dir / "memory" / "journal" / probe_name
                    orca_text = orca_probe.read_text(encoding="utf-8") if orca_probe.is_file() else ""
                    ok_orca = marker_a in orca_text and marker_b in orca_text
                checks.append(
                    CheckResult(
                        name="shared.verify_writes",
                        ok=ok_direct and ok_orca,
                        message="Round-trip and concurrent append verification passed"
                        if ok_direct and ok_orca
                        else "Verification probe did not observe both concurrent entries",
                    )
                )
        finally:
            try:
                probe_path.unlink(missing_ok=True)
            except OSError:
                pass
            lock_key = hashlib.sha256(str(probe_path.resolve()).encode("utf-8")).hexdigest()
            lock_path = paths.shared_dir / LOCKS_DIRNAME / f"{lock_key}.lock"
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    return {
        "ok": all(c.ok for c in checks),
        "shared_dir": str(paths.shared_dir),
        "memory_dir": str(paths.memory_root),
        "checks": [c.model_dump() for c in checks],
        "warnings": warnings,
    }


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def rollback_shared_memory(
    paths: SharedMemoryPaths,
    dry_run: bool = False,
) -> SharedMemoryReport:
    """Revert the latest setup run recorded in .pab-manifest.json without deleting canonical memory."""
    manifest_path = paths.shared_dir / MANIFEST_FILENAME
    steps: list[SharedMemoryStep] = []
    warnings: list[str] = []

    if not manifest_path.is_file():
        return SharedMemoryReport(
            ok=True,
            dry_run=dry_run,
            shared_dir=str(paths.shared_dir),
            memory_dir=str(paths.memory_root),
            timestamp=_utc_iso(),
            steps=[
                SharedMemoryStep(
                    bot=None,
                    action="skipped",
                    target=str(manifest_path),
                    message="No manifest found; nothing to roll back",
                )
            ],
        )

    try:
        manifest = _load_manifest(manifest_path)
    except ValueError as exc:
        return SharedMemoryReport(
            ok=False,
            dry_run=dry_run,
            shared_dir=str(paths.shared_dir),
            memory_dir=str(paths.memory_root),
            timestamp=_utc_iso(),
            steps=[
                SharedMemoryStep(
                    bot=None,
                    action="error",
                    target=str(manifest_path),
                    message=str(exc),
                )
            ],
        )

    runs = manifest["runs"]
    if not runs:
        return SharedMemoryReport(
            ok=True,
            dry_run=dry_run,
            shared_dir=str(paths.shared_dir),
            memory_dir=str(paths.memory_root),
            timestamp=_utc_iso(),
            steps=[
                SharedMemoryStep(
                    bot=None,
                    action="skipped",
                    target=str(manifest_path),
                    message="No recorded runs to roll back",
                )
            ],
        )

    latest = runs[-1]
    actions = list(reversed(latest.get("actions", [])))

    for action in actions:
        kind = action.get("kind")
        target = Path(action["path"])

        if kind == "file_restore":
            backup_path = Path(action["backup_path"])
            if not backup_path.is_file():
                steps.append(
                    SharedMemoryStep(
                        action="error",
                        target=str(target),
                        message=f"Backup file missing: {backup_path}",
                        backup_path=str(backup_path),
                    )
                )
                continue
            if dry_run:
                steps.append(
                    SharedMemoryStep(
                        action="planned",
                        target=str(target),
                        message=f"Would restore from {backup_path}",
                        backup_path=str(backup_path),
                    )
                )
            else:
                content = backup_path.read_text(encoding="utf-8")
                _atomic_write_text(target, content, preserve_mode_from=backup_path)
                steps.append(
                    SharedMemoryStep(
                        action="applied",
                        target=str(target),
                        message=f"Restored from {backup_path}",
                        backup_path=str(backup_path),
                    )
                )

        elif kind == "file_created":
            if _is_within(target, paths.memory_root):
                warnings.append(f"Refusing to delete canonical memory path during rollback: {target}")
                steps.append(
                    SharedMemoryStep(
                        action="skipped",
                        target=str(target),
                        message="Skipped deleting path inside canonical memory root",
                    )
                )
                continue
            if not target.exists() and not target.is_symlink():
                steps.append(SharedMemoryStep(action="unchanged", target=str(target), message="File already absent"))
            elif dry_run:
                steps.append(SharedMemoryStep(action="planned", target=str(target), message="Would remove created file"))
            else:
                target.unlink(missing_ok=True)
                steps.append(SharedMemoryStep(action="applied", target=str(target), message="Removed created file"))

        elif kind == "symlink_created":
            if not target.is_symlink():
                steps.append(SharedMemoryStep(action="unchanged", target=str(target), message="Symlink already absent"))
            elif dry_run:
                steps.append(SharedMemoryStep(action="planned", target=str(target), message="Would remove created symlink"))
            else:
                target.unlink()
                steps.append(SharedMemoryStep(action="applied", target=str(target), message="Removed created symlink"))

        elif kind == "symlink_replaced":
            prev_target = action["previous_target"]
            if dry_run:
                steps.append(
                    SharedMemoryStep(
                        action="planned",
                        target=str(target),
                        message=f"Would restore symlink target -> {prev_target}",
                    )
                )
            else:
                if target.is_symlink():
                    target.unlink()
                os.symlink(prev_target, target)
                steps.append(
                    SharedMemoryStep(
                        action="applied",
                        target=str(target),
                        message=f"Restored symlink target -> {prev_target}",
                    )
                )

        elif kind == "dir_migrated_to_symlink":
            backup_dir = Path(action["backup_path"])
            if not backup_dir.exists():
                steps.append(
                    SharedMemoryStep(
                        action="error",
                        target=str(target),
                        message=f"Backup directory missing: {backup_dir}",
                        backup_path=str(backup_dir),
                    )
                )
                continue
            if dry_run:
                steps.append(
                    SharedMemoryStep(
                        action="planned",
                        target=str(target),
                        message=f"Would remove symlink and restore directory from {backup_dir}",
                        backup_path=str(backup_dir),
                    )
                )
            else:
                if target.is_symlink():
                    target.unlink()
                if target.exists():
                    steps.append(
                        SharedMemoryStep(
                            action="error",
                            target=str(target),
                            message="Target already exists and is not a symlink; refusing to overwrite",
                            backup_path=str(backup_dir),
                        )
                    )
                    continue
                shutil.move(str(backup_dir), str(target))
                steps.append(
                    SharedMemoryStep(
                        action="applied",
                        target=str(target),
                        message=f"Removed symlink and restored directory from {backup_dir}",
                        backup_path=str(backup_dir),
                    )
                )
        else:
            steps.append(
                SharedMemoryStep(
                    action="skipped",
                    target=str(target),
                    message=f"Unknown manifest action kind: {kind}",
                )
            )

    ok = all(s.action != "error" for s in steps)
    if not dry_run and ok:
        manifest["runs"].pop()
        _save_manifest(manifest_path, manifest)

    return SharedMemoryReport(
        ok=ok,
        dry_run=dry_run,
        shared_dir=str(paths.shared_dir),
        memory_dir=str(paths.memory_root),
        timestamp=_utc_iso(),
        steps=steps,
        warnings=warnings,
    )
