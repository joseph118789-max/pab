"""Tests for host-level shared memory management across Orca, OpenClaw, and Hermes."""

from __future__ import annotations

import concurrent.futures
import json
import multiprocessing
import os
from pathlib import Path
import stat

import pytest
from typer.testing import CliRunner

from pab.cli.main import app
from pab.memory.shared import (
    MANIFEST_FILENAME,
    POLICY_MARKER_BEGIN,
    POLICY_MARKER_END,
    SHARED_SUBDIRS,
    _default_orca_dir,
    append_shared_entry,
    check_shared_memory,
    discover_bots,
    merge_openclaw_extra_paths,
    resolve_shared_paths,
    rollback_shared_memory,
    setup_shared_memory,
    upsert_policy_block,
)

runner = CliRunner()


def _make_env(tmp_path: Path, profile: str | None = None) -> dict[str, Path]:
    shared_dir = tmp_path / "ai-shared"
    orca_dir = tmp_path / "orca-bot"
    orca_dir.mkdir(parents=True)
    openclaw_home = tmp_path / "openclaw"
    openclaw_workspace = openclaw_home / "workspace"
    openclaw_workspace.mkdir(parents=True)
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True)
    if profile and profile != "default":
        (hermes_home / "profiles" / profile).mkdir(parents=True)
    return {
        "shared_dir": shared_dir,
        "orca_dir": orca_dir,
        "openclaw_home": openclaw_home,
        "openclaw_workspace": openclaw_workspace,
        "hermes_home": hermes_home,
    }


def _mp_append_worker(args: tuple[str, str, str, str, str]) -> None:
    shared_dir, openclaw_home, hermes_home, filename, marker = args
    paths = resolve_shared_paths(
        shared_dir=Path(shared_dir),
        openclaw_home=Path(openclaw_home),
        hermes_home=Path(hermes_home),
    )
    append_shared_entry(paths, "hermes", "journal", filename, marker)


def test_merge_openclaw_extra_paths_preserves_and_deduplicates(tmp_path: Path):
    real_mem = tmp_path / "real-shared" / "memory"
    real_mem.mkdir(parents=True)
    sym_mem = tmp_path / "sym-shared-memory"
    os.symlink(real_mem, sym_mem)
    other_dir = tmp_path / "other-notes"
    other_dir.mkdir()

    original = {
        "gateway": {"token": "super-secret-gateway-token"},
        "memory": {
            "search": {
                "provider": "gemini",
                "remote": {"apiKey": "${GOOGLE_WEB_SEARCH_API_KEY}"},
                "extraPaths": [
                    str(other_dir),
                    {"path": str(other_dir), "evergreen": False},
                    str(sym_mem),
                    {"path": str(real_mem), "evergreen": False},
                ],
            }
        },
    }
    snapshot = json.loads(json.dumps(original))

    updated, changed = merge_openclaw_extra_paths(original, sym_mem, evergreen=True)
    assert changed is True
    assert original == snapshot  # input not mutated

    assert updated["gateway"]["token"] == "super-secret-gateway-token"
    ms = updated["memory"]["search"]
    assert ms["provider"] == "gemini"
    assert ms["remote"]["apiKey"] == "${GOOGLE_WEB_SEARCH_API_KEY}"
    assert ms["extraPaths"] == [
        str(other_dir),
        {"path": str(real_mem.resolve()), "evergreen": True},
    ]

    updated2, changed2 = merge_openclaw_extra_paths(updated, real_mem, evergreen=True)
    assert changed2 is False
    assert updated2 == updated


def test_upsert_policy_block_append_replace_and_idempotent():
    existing = "# Existing Rules\n\nKeep me intact.\n"
    out1, changed1 = upsert_policy_block(existing, "Policy v1")
    assert changed1 is True
    assert "# Existing Rules" in out1
    assert "Keep me intact." in out1
    assert POLICY_MARKER_BEGIN in out1
    assert POLICY_MARKER_END in out1
    assert "Policy v1" in out1

    out2, changed2 = upsert_policy_block(out1, "Policy v1")
    assert changed2 is False
    assert out2 == out1

    out3, changed3 = upsert_policy_block(out2, "Policy v2")
    assert changed3 is True
    assert "Policy v1" not in out3
    assert "Policy v2" in out3
    assert "Keep me intact." in out3


def test_resolve_shared_paths_env_and_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    custom_shared = tmp_path / "env-shared"
    monkeypatch.setenv("PAB_SHARED_MEMORY_DIR", str(custom_shared))
    oc_home = tmp_path / "oc"
    oc_ws = tmp_path / "custom-oc-ws"
    oc_home.mkdir()
    (oc_home / "openclaw.json").write_text(
        json.dumps({"agents": {"defaults": {"workspace": str(oc_ws)}}}),
        encoding="utf-8",
    )
    hermes_home = tmp_path / "hermes-home"

    p_default = resolve_shared_paths(openclaw_home=oc_home, hermes_home=hermes_home)
    assert p_default.shared_dir == custom_shared.resolve()
    assert p_default.memory_root == (custom_shared / "memory").resolve()
    assert p_default.openclaw_workspace == oc_ws.resolve()
    assert p_default.hermes_profile_dir == hermes_home.resolve()
    assert p_default.hermes_target_dir == hermes_home.resolve()

    p_named = resolve_shared_paths(
        openclaw_home=oc_home,
        hermes_home=hermes_home,
        hermes_profile="researcher",
    )
    assert p_named.hermes_profile_dir == (hermes_home / "profiles" / "researcher").resolve()
    assert p_named.hermes_target_dir == p_named.hermes_profile_dir

    custom_hws = tmp_path / "hermes-ws"
    p_ws = resolve_shared_paths(
        openclaw_home=oc_home,
        hermes_home=hermes_home,
        hermes_profile="researcher",
        hermes_workspace=custom_hws,
    )
    assert p_ws.hermes_target_dir == custom_hws.resolve()


def test_setup_dry_run_makes_no_writes(tmp_path: Path):
    env = _make_env(tmp_path)
    (env["openclaw_home"] / "openclaw.json").write_text(json.dumps({"existing": True}), encoding="utf-8")
    paths = resolve_shared_paths(**env)

    report = setup_shared_memory(paths, dry_run=True)
    assert report.ok is True
    assert report.dry_run is True
    assert any(s.action == "planned" for s in report.steps)
    assert not env["shared_dir"].exists()
    assert not (env["orca_dir"] / "memory").exists()
    assert not (env["openclaw_workspace"] / "AGENTS.md").exists()
    assert not (env["hermes_home"] / "AGENTS.md").exists()


def test_setup_idempotent_orca_migration_openclaw_hermes_and_rollback(tmp_path: Path):
    env = _make_env(tmp_path)
    # Prepare Orca with real memory dir + existing MEMORY.md
    orca_mem = env["orca_dir"] / "memory"
    (orca_mem / "journal").mkdir(parents=True)
    (orca_mem / "journal" / "from-orca.md").write_text("orca note\n", encoding="utf-8")
    (orca_mem / "journal" / "conflict.md").write_text("orca version\n", encoding="utf-8")
    (env["orca_dir"] / "MEMORY.md").write_text("# Orca Memory\nCurated fact.\n", encoding="utf-8")

    # Pre-seed canonical conflict file to verify non-destructive merge
    canon_conflict = env["shared_dir"] / "memory" / "journal" / "conflict.md"
    canon_conflict.parent.mkdir(parents=True)
    canon_conflict.write_text("canonical version\n", encoding="utf-8")

    # OpenClaw config with mode 0o600 and secrets + existing AGENTS.md
    oc_cfg_path = env["openclaw_home"] / "openclaw.json"
    oc_cfg = {
        "gateway": {"secret": "my-secret-value-123456"},
        "memory": {"search": {"provider": "local", "extraPaths": ["/existing/path"]}},
    }
    oc_cfg_path.write_text(json.dumps(oc_cfg, indent=2), encoding="utf-8")
    os.chmod(oc_cfg_path, 0o600)
    oc_agents = env["openclaw_workspace"] / "AGENTS.md"
    oc_agents.write_text("# OpenClaw Rules\nDo good.\n", encoding="utf-8")
    oc_local_mem = env["openclaw_workspace"] / "memory"
    oc_local_mem.mkdir()
    (oc_local_mem / "local.md").write_text("stay local\n", encoding="utf-8")

    # Hermes .env and memories/ must never be touched
    env_file = env["hermes_home"] / ".env"
    env_content = "HERMES_API_KEY=super-private-token-abcdef\n"
    env_file.write_text(env_content, encoding="utf-8")
    hermes_memories = env["hermes_home"] / "memories"
    hermes_memories.mkdir()
    (hermes_memories / "private.md").write_text("hermes private\n", encoding="utf-8")

    paths = resolve_shared_paths(**env)

    # First setup
    report1 = setup_shared_memory(paths)
    assert report1.ok is True
    assert report1.follow_up_commands == ["openclaw gateway restart", "openclaw memory index --force"]

    # Canonical layout & non-destructive merge
    for sub in SHARED_SUBDIRS:
        assert (paths.memory_root / sub).is_dir()
    assert (paths.memory_root / "journal" / "from-orca.md").read_text(encoding="utf-8") == "orca note\n"
    assert canon_conflict.read_text(encoding="utf-8") == "canonical version\n"
    assert "Curated fact." in (paths.memory_root / "MEMORY.md").read_text(encoding="utf-8")

    # Orca symlink + backup directory
    assert orca_mem.is_symlink()
    assert orca_mem.resolve() == paths.memory_root.resolve()
    orca_backups = list(env["orca_dir"].glob("memory.backup.*"))
    assert len(orca_backups) == 1
    assert (orca_backups[0] / "journal" / "from-orca.md").is_file()

    # OpenClaw config preserved keys, mode 0o600, resolved non-symlink path
    assert stat.S_IMODE(oc_cfg_path.stat().st_mode) == 0o600
    updated_oc = json.loads(oc_cfg_path.read_text(encoding="utf-8"))
    assert updated_oc["gateway"]["secret"] == "my-secret-value-123456"
    assert updated_oc["memory"]["search"]["provider"] == "local"
    assert "/existing/path" in updated_oc["memory"]["search"]["extraPaths"]
    assert {
        "path": str(paths.memory_root.resolve()),
        "evergreen": True,
    } in updated_oc["memory"]["search"]["extraPaths"]
    assert not oc_local_mem.is_symlink()
    assert (oc_local_mem / "local.md").is_file()
    assert "# OpenClaw Rules" in oc_agents.read_text(encoding="utf-8")
    assert POLICY_MARKER_BEGIN in oc_agents.read_text(encoding="utf-8")

    # Hermes .env and memories/ untouched, AGENTS.md updated
    assert env_file.read_text(encoding="utf-8") == env_content
    assert not hermes_memories.is_symlink()
    assert (hermes_memories / "private.md").is_file()
    assert POLICY_MARKER_BEGIN in (env["hermes_home"] / "AGENTS.md").read_text(encoding="utf-8")

    # Idempotent second setup creates no new manifest run
    manifest_before = json.loads((paths.shared_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    report2 = setup_shared_memory(paths)
    assert report2.ok is True
    assert all(s.action == "unchanged" for s in report2.steps)
    manifest_after = json.loads((paths.shared_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert len(manifest_after["runs"]) == len(manifest_before["runs"]) == 1

    # Status passes including verify_writes (and cleans up temp probe)
    status = check_shared_memory(paths, verify_writes=True)
    assert status["ok"] is True
    assert list((paths.memory_root / "journal").glob(".pab-verify-*")) == []

    # Add a canonical entry after setup; rollback must NOT delete it
    post_entry = append_shared_entry(paths, "orca", "journal", "keep.md", "survives rollback")
    assert post_entry.is_file()

    # Dry-run rollback leaves everything in place
    rb_dry = rollback_shared_memory(paths, dry_run=True)
    assert rb_dry.ok is True
    assert orca_mem.is_symlink()

    # Real rollback restores prior state
    rb = rollback_shared_memory(paths)
    assert rb.ok is True
    assert not orca_mem.is_symlink()
    assert orca_mem.is_dir()
    assert (orca_mem / "journal" / "from-orca.md").is_file()
    assert stat.S_IMODE(oc_cfg_path.stat().st_mode) == 0o600
    assert json.loads(oc_cfg_path.read_text(encoding="utf-8")) == oc_cfg
    assert oc_agents.read_text(encoding="utf-8") == "# OpenClaw Rules\nDo good.\n"
    assert not (env["hermes_home"] / "AGENTS.md").exists()
    assert not (paths.shared_dir / "README.md").exists()
    # Canonical memory preserved
    assert post_entry.is_file()
    assert "survives rollback" in post_entry.read_text(encoding="utf-8")
    assert (paths.memory_root / "journal" / "from-orca.md").is_file()


def test_orca_foreign_symlink_guard_and_force_rollback(tmp_path: Path):
    env = _make_env(tmp_path)
    other_target = tmp_path / "foreign-memory"
    other_target.mkdir()
    orca_mem = env["orca_dir"] / "memory"
    os.symlink(other_target, orca_mem)

    paths = resolve_shared_paths(**env)

    # Without --force: error and untouched
    r_err = setup_shared_memory(paths, bots=("orca",), force=False)
    assert r_err.ok is False
    assert any(s.bot == "orca" and s.action == "error" for s in r_err.steps)
    assert orca_mem.is_symlink()
    assert orca_mem.resolve() == other_target.resolve()

    # With --force: replaces symlink
    r_ok = setup_shared_memory(paths, bots=("orca",), force=True)
    assert r_ok.ok is True
    assert orca_mem.resolve() == paths.memory_root.resolve()

    # Rollback restores the original foreign symlink target
    rb = rollback_shared_memory(paths)
    assert rb.ok is True
    assert orca_mem.is_symlink()
    assert orca_mem.resolve() == other_target.resolve()


def test_openclaw_invalid_json_not_overwritten(tmp_path: Path):
    env = _make_env(tmp_path)
    cfg_path = env["openclaw_home"] / "openclaw.json"
    bad_json = "{not valid json!!!"
    cfg_path.write_text(bad_json, encoding="utf-8")
    paths = resolve_shared_paths(**env)

    report = setup_shared_memory(paths, bots=("openclaw",))
    assert report.ok is False
    assert any(s.bot == "openclaw" and s.action == "error" for s in report.steps)
    assert cfg_path.read_text(encoding="utf-8") == bad_json


def test_default_orca_dir_autodetects_bot_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """With no --orca-dir, discovery must locate ~/.orca/bots/<name>/ automatically."""
    home = tmp_path / "home"
    bots_root = home / ".orca" / "bots"
    bot_dir = bots_root / "joseph"
    bot_dir.mkdir(parents=True)
    (bot_dir / "bot.json").write_text(json.dumps({"id": "x", "name": "Joseph"}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PAB_ORCA_DIR", raising=False)

    detected = _default_orca_dir()
    assert detected is not None
    assert detected == bot_dir.resolve()


def test_default_orca_dir_prefers_bot_already_wired_to_shared_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """With several bots, pick the one whose memory symlink resolves to shared memory."""
    home = tmp_path / "home"
    bots_root = home / ".orca" / "bots"
    shared_mem = home / ".local" / "share" / "ai-shared" / "memory"
    shared_mem.mkdir(parents=True)

    for name in ("alpha", "zeta"):
        bot_dir = bots_root / name
        bot_dir.mkdir(parents=True)
        (bot_dir / "bot.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    os.symlink(shared_mem, bots_root / "zeta" / "memory")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PAB_ORCA_DIR", raising=False)

    detected = _default_orca_dir()
    assert detected is not None
    assert detected == (bots_root / "zeta").resolve()


def test_default_orca_dir_returns_none_without_orca_install(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PAB_ORCA_DIR", raising=False)

    assert _default_orca_dir() is None


def test_resolve_shared_paths_autodetects_orca_when_not_supplied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    home = tmp_path / "home"
    bot_dir = home / ".orca" / "bots" / "joseph"
    bot_dir.mkdir(parents=True)
    (bot_dir / "bot.json").write_text(json.dumps({"name": "Joseph"}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PAB_ORCA_DIR", raising=False)

    paths = resolve_shared_paths()
    assert paths.orca_dir is not None
    assert paths.orca_dir == bot_dir.resolve()


def test_discover_is_read_only_secret_safe_and_warns_symlinks(tmp_path: Path):
    env = _make_env(tmp_path, profile="ops")
    secret_oc = "sk-123456789012345678901234567890123456"
    secret_env = "HERMES_SECRET=top-secret-env-value-999999"
    (env["openclaw_home"] / "openclaw.json").write_text(
        json.dumps({"gateway": {"apiKey": secret_oc}}),
        encoding="utf-8",
    )
    (env["hermes_home"] / ".env").write_text(secret_env, encoding="utf-8")
    os.symlink(tmp_path / "nowhere", env["openclaw_workspace"] / "memory")
    os.symlink(tmp_path / "nowhere2", env["hermes_home"] / "profiles" / "ops" / "memories")

    paths = resolve_shared_paths(**env, hermes_profile="ops")
    info = discover_bots(paths)
    serialized = json.dumps(info)

    assert secret_oc not in serialized
    assert secret_env not in serialized
    assert "top-secret-env-value-999999" not in serialized
    assert info["bots"]["hermes"]["details"]["has_env_file"] is True
    assert info["bots"]["hermes"]["details"]["active_profile"] == "ops"
    assert "ops" in info["bots"]["hermes"]["details"]["profiles"]
    assert info["bots"]["openclaw"]["details"]["workspace_memory_is_symlink"] is True
    assert info["bots"]["hermes"]["details"]["memories_is_symlink"] is True
    assert len(info["warnings"]) >= 2
    assert not env["shared_dir"].exists()


def test_status_fails_on_symlinked_extra_path_and_symlinked_bot_dirs(tmp_path: Path):
    env = _make_env(tmp_path)
    paths = resolve_shared_paths(**env)
    setup_shared_memory(paths)

    # Replace OpenClaw extraPaths entry with a symlink pointing to memory_root
    sym_root = tmp_path / "sym-root-mem"
    os.symlink(paths.memory_root, sym_root)
    cfg_path = env["openclaw_home"] / "openclaw.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["memory"]["search"]["extraPaths"] = [{"path": str(sym_root), "evergreen": True}]
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    # Symlink OpenClaw workspace/memory and Hermes memories/
    os.symlink(paths.memory_root, env["openclaw_workspace"] / "memory")
    os.symlink(paths.memory_root, env["hermes_home"] / "memories")

    status = check_shared_memory(paths)
    assert status["ok"] is False
    by_name = {c["name"]: c for c in status["checks"]}
    assert by_name["openclaw.extra_paths"]["ok"] is False
    assert by_name["openclaw.workspace_memory_local"]["ok"] is False
    assert by_name["hermes.memories_not_symlink"]["ok"] is False


def test_append_path_traversal_redaction_and_unverified(tmp_path: Path):
    env = _make_env(tmp_path)
    paths = resolve_shared_paths(**env)

    with pytest.raises(ValueError, match="Path traversal"):
        append_shared_entry(paths, "orca", "journal", "../escape.md", "nope")

    with pytest.raises(ValueError, match="relative|Path traversal"):
        append_shared_entry(paths, "orca", "journal", str(tmp_path / "abs.md"), "nope")

    target = append_shared_entry(
        paths,
        bot="openclaw",
        category="decisions",
        filename="auth.md",
        content=(
            "api_key=abcdef1234567890abcdef\n"
            "token: ghp_123456789012345678901234567890123456\n"
            "password=mySuperSecretPassword\n"
        ),
        author="agent-a",
        unverified=True,
    )
    text = target.read_text(encoding="utf-8")
    assert "abcdef1234567890abcdef" not in text
    assert "ghp_123456789012345678901234567890123456" not in text
    assert "mySuperSecretPassword" not in text
    assert "[REDACTED]" in text
    assert "bot=openclaw" in text
    assert "author=agent-a" in text
    assert "[UNVERIFIED]" in text


def test_append_concurrent_threads_and_processes(tmp_path: Path):
    env = _make_env(tmp_path)
    paths = resolve_shared_paths(**env)

    # Multi-threaded
    n_threads = 20
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = [
            pool.submit(append_shared_entry, paths, "orca", "journal", "threads.md", f"thread-marker-{i:03d}")
            for i in range(n_threads)
        ]
        for fut in futs:
            fut.result()

    thread_text = (paths.memory_root / "journal" / "threads.md").read_text(encoding="utf-8")
    for i in range(n_threads):
        assert f"thread-marker-{i:03d}" in thread_text

    # Multi-process
    n_procs = 12
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=4) as pool:
        pool.map(
            _mp_append_worker,
            [
                (
                    str(env["shared_dir"]),
                    str(env["openclaw_home"]),
                    str(env["hermes_home"]),
                    "procs.md",
                    f"proc-marker-{i:03d}",
                )
                for i in range(n_procs)
            ],
        )

    proc_text = (paths.memory_root / "journal" / "procs.md").read_text(encoding="utf-8")
    for i in range(n_procs):
        assert f"proc-marker-{i:03d}" in proc_text


def test_cli_end_to_end(tmp_path: Path):
    env = _make_env(tmp_path)
    common = [
        "--shared-dir",
        str(env["shared_dir"]),
        "--orca-dir",
        str(env["orca_dir"]),
        "--openclaw-home",
        str(env["openclaw_home"]),
        "--openclaw-workspace",
        str(env["openclaw_workspace"]),
        "--hermes-home",
        str(env["hermes_home"]),
    ]

    # Help works
    res_help = runner.invoke(app, ["memory", "shared", "--help"])
    assert res_help.exit_code == 0
    for cmd in ("discover", "setup", "status", "append", "rollback"):
        assert cmd in res_help.stdout

    # Status fails before setup
    res_pre = runner.invoke(app, ["memory", "shared", "status", *common, "--json"])
    assert res_pre.exit_code == 1
    assert json.loads(res_pre.stdout)["ok"] is False

    # Discover JSON
    res_disc = runner.invoke(app, ["memory", "shared", "discover", *common, "--json"])
    assert res_disc.exit_code == 0
    assert json.loads(res_disc.stdout)["bots"]["hermes"]["detected"] is True

    # Setup dry-run
    res_dry = runner.invoke(app, ["memory", "shared", "setup", *common, "--dry-run", "--json"])
    assert res_dry.exit_code == 0
    assert json.loads(res_dry.stdout)["dry_run"] is True
    assert not env["shared_dir"].exists()

    # Setup real
    res_setup = runner.invoke(app, ["memory", "shared", "setup", *common, "--json"])
    assert res_setup.exit_code == 0
    setup_data = json.loads(res_setup.stdout)
    assert setup_data["ok"] is True
    assert "openclaw gateway restart" in setup_data["follow_up_commands"]

    # Status with verify-writes
    res_status = runner.invoke(app, ["memory", "shared", "status", *common, "--verify-writes", "--json"])
    assert res_status.exit_code == 0
    assert json.loads(res_status.stdout)["ok"] is True

    # Append via --content and via stdin (-)
    res_app1 = runner.invoke(
        app,
        [
            "memory",
            "shared",
            "append",
            *common,
            "--bot",
            "openclaw",
            "--category",
            "knowledge",
            "--file",
            "cli.md",
            "--content",
            "direct entry",
            "--unverified",
            "--json",
        ],
    )
    assert res_app1.exit_code == 0
    cli_file = Path(json.loads(res_app1.stdout)["path"])
    res_app2 = runner.invoke(
        app,
        [
            "memory",
            "shared",
            "append",
            *common,
            "--bot",
            "hermes",
            "--category",
            "knowledge",
            "--file",
            "cli.md",
            "--content",
            "-",
            "--json",
        ],
        input="stdin entry\n",
    )
    assert res_app2.exit_code == 0
    content = cli_file.read_text(encoding="utf-8")
    assert "direct entry" in content
    assert "[UNVERIFIED]" in content
    assert "stdin entry" in content

    # Path traversal exits non-zero
    res_bad = runner.invoke(
        app,
        [
            "memory",
            "shared",
            "append",
            *common,
            "--bot",
            "orca",
            "--category",
            "journal",
            "--file",
            "../evil.md",
            "--content",
            "nope",
        ],
    )
    assert res_bad.exit_code == 1

    # Rollback
    res_rb = runner.invoke(app, ["memory", "shared", "rollback", *common, "--json"])
    assert res_rb.exit_code == 0
    assert json.loads(res_rb.stdout)["ok"] is True
    assert cli_file.is_file()
