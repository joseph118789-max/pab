"""Tests for the Orca bot provider adapter."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pab.core.exceptions import AgentValidationError
from pab.core.models.agent import (
    AgentIdentity,
    AgentInstructions,
    AgentPreferences,
    CanonicalAgentDefinition,
    ProviderConfig,
)
from pab.core.models.skill import CanonicalSkill, SkillManifest
from pab.providers.orca import adapter as orca_adapter
from pab.providers.orca import agents as orca_agents
from pab.providers.orca import sessions as orca_sessions
from pab.providers.orca import skills as orca_skills
from pab.providers.orca.adapter import OrcaAdapter
from pab.providers.orca.config import (
    default_bot_dir,
    get_overlay_path,
    list_bot_dirs,
    resolve_bot_dir,
)


@pytest.fixture
def orca_home(tmp_path: Path) -> Path:
    home = tmp_path / ".orca"
    (home / "bots").mkdir(parents=True)
    return home


def _make_bot(home: Path, name: str, manifest_name: str, agent: str = "antigravity") -> Path:
    bot_dir = home / "bots" / name
    bot_dir.mkdir(parents=True, exist_ok=True)
    (bot_dir / "bot.json").write_text(
        json.dumps({"id": f"id-{name}", "name": manifest_name, "agent": agent, "members": []}),
        encoding="utf-8",
    )
    (bot_dir / "AGENTS.md").write_text("# Orca-owned\n", encoding="utf-8")
    (bot_dir / "SOUL.md").write_text(
        f"# {manifest_name}\n\nI help with {name} things.\n\n## How I work\n- Be useful.\n",
        encoding="utf-8",
    )
    return bot_dir


@pytest.fixture
def no_cli(monkeypatch):
    """Force every Orca CLI call to fail so tests stay hermetic."""

    def _fail(args, timeout=20.0):
        return {"ok": False, "error": "cli disabled in test"}

    monkeypatch.setattr(orca_agents, "run_orca_json", _fail)
    monkeypatch.setattr(orca_skills, "run_orca_json", _fail)
    monkeypatch.setattr(orca_sessions, "run_orca_json", _fail)


@pytest.fixture
def definition() -> CanonicalAgentDefinition:
    return CanonicalAgentDefinition(
        id="ops-bot",
        name="Ops Bot",
        description="Keeps the host healthy",
        identity=AgentIdentity(role="Ops Engineer", persona="Calm operator", objective="Keep things up"),
        instructions=AgentInstructions(system_prompt="Check services, report clearly."),
        preferences=AgentPreferences(model="inherit", reasoning_effort="high"),
        providers={"orca": ProviderConfig(extensions={"agent": "claude"})},
    )


def test_detect_and_capabilities(orca_home: Path, no_cli):
    adapter = OrcaAdapter(home_dir=orca_home)
    assert adapter.name == "orca"
    assert adapter.detect() is True  # home dir exists
    caps = adapter.capabilities()
    assert caps["bots"] is True
    assert caps["native_resume"] is False
    assert "bot.json" in caps["orca_owned_files"]
    assert "list_memories" in adapter.supported_operations()


def test_list_bots_reads_filesystem(orca_home: Path, no_cli):
    _make_bot(orca_home, "joseph", "Joseph")
    adapter = OrcaAdapter(home_dir=orca_home)
    bots = adapter.list_agents()
    assert len(bots) == 1
    assert bots[0]["id"] == "joseph"
    assert bots[0]["name"] == "Joseph"
    assert bots[0]["agent"] == "antigravity"
    assert bots[0]["description"] == "I help with joseph things."
    assert bots[0]["managed_by_pab"] is False
    assert adapter.get_agent("Joseph")["id"] == "joseph"


def test_compile_creates_bot_with_overlay(orca_home: Path, no_cli, definition):
    adapter = OrcaAdapter(home_dir=orca_home)
    result = adapter.create_agent(definition)

    bot_dir = orca_home / "bots" / "ops-bot"
    assert result["created"] is True
    assert (bot_dir / "bot.json").is_file()
    manifest = json.loads((bot_dir / "bot.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "Ops Bot"
    assert manifest["agent"] == "claude"

    soul = (bot_dir / "SOUL.md").read_text(encoding="utf-8")
    assert "Ops Engineer" in soul
    assert "Check services, report clearly." in soul

    overlay = json.loads(get_overlay_path(bot_dir).read_text(encoding="utf-8"))
    assert overlay["managed_by"] == "pab"
    assert overlay["agent"]["id"] == "ops-bot"


def test_compile_refuses_to_clobber_unmanaged_bot(orca_home: Path, no_cli, definition):
    bot_dir = _make_bot(orca_home, "ops-bot", "Ops Bot")
    original_manifest = (bot_dir / "bot.json").read_text(encoding="utf-8")
    original_agents_md = (bot_dir / "AGENTS.md").read_text(encoding="utf-8")
    original_soul = (bot_dir / "SOUL.md").read_text(encoding="utf-8")

    adapter = OrcaAdapter(home_dir=orca_home)
    with pytest.raises(AgentValidationError):
        adapter.create_agent(definition)

    assert (bot_dir / "bot.json").read_text(encoding="utf-8") == original_manifest
    assert (bot_dir / "AGENTS.md").read_text(encoding="utf-8") == original_agents_md
    assert (bot_dir / "SOUL.md").read_text(encoding="utf-8") == original_soul
    assert not get_overlay_path(bot_dir).exists()


def test_compile_adopts_existing_bot_when_explicit(orca_home: Path, no_cli, definition):
    bot_dir = _make_bot(orca_home, "ops-bot", "Ops Bot")
    original_manifest = (bot_dir / "bot.json").read_text(encoding="utf-8")
    original_agents_md = (bot_dir / "AGENTS.md").read_text(encoding="utf-8")

    definition.providers["orca"].extensions["adopt"] = True
    adapter = OrcaAdapter(home_dir=orca_home)
    result = adapter.create_agent(definition)

    assert result["created"] is False
    # Orca-owned files untouched.
    assert (bot_dir / "bot.json").read_text(encoding="utf-8") == original_manifest
    assert (bot_dir / "AGENTS.md").read_text(encoding="utf-8") == original_agents_md
    # PAB-owned files are written.
    assert get_overlay_path(bot_dir).is_file()
    assert "Ops Engineer" in (bot_dir / "SOUL.md").read_text(encoding="utf-8")


def test_delete_refuses_orca_owned_bot(orca_home: Path, no_cli):
    bot_dir = _make_bot(orca_home, "joseph", "Joseph")
    adapter = OrcaAdapter(home_dir=orca_home)
    assert adapter.delete_agent("joseph") is False
    assert bot_dir.is_dir()


def test_delete_removes_pab_managed_bot(orca_home: Path, no_cli, definition):
    adapter = OrcaAdapter(home_dir=orca_home)
    adapter.create_agent(definition)
    assert adapter.delete_agent("ops-bot") is True
    assert not (orca_home / "bots" / "ops-bot").exists()


def test_export_canonical_agent_roundtrip(orca_home: Path, no_cli, definition):
    adapter = OrcaAdapter(home_dir=orca_home)
    adapter.create_agent(definition)
    exported = adapter.export_canonical_agent("ops-bot")
    assert exported is not None
    assert exported.id == "ops-bot"
    assert exported.identity.role == "Ops Engineer"


def test_export_canonical_agent_from_native_bot(orca_home: Path, no_cli):
    _make_bot(orca_home, "joseph", "Joseph")
    adapter = OrcaAdapter(home_dir=orca_home)
    exported = adapter.export_canonical_agent("joseph")
    assert exported is not None
    assert exported.name == "Joseph"
    assert exported.providers["orca"].extensions["agent"] == "antigravity"


def test_skills_install_list_remove(orca_home: Path, no_cli):
    _make_bot(orca_home, "joseph", "Joseph")
    adapter = OrcaAdapter(home_dir=orca_home)
    skill = CanonicalSkill(
        manifest=SkillManifest(name="orca-ops", description="Orca ops helper"),
        body="Do the thing.",
    )
    assert adapter.install_skill(skill) is True

    listed = adapter.list_skills()
    assert [s["name"] for s in listed] == ["orca-ops"]
    assert listed[0]["bot"] == "joseph"
    assert listed[0]["description"] == "Orca ops helper"

    assert adapter.remove_skill("orca-ops") is True
    assert adapter.list_skills() == []


def test_skills_list_includes_global_cli_skills(orca_home: Path, monkeypatch):
    _make_bot(orca_home, "joseph", "Joseph")

    def _ok(args, timeout=20.0):
        if args[:2] == ["skills", "installed"]:
            return {"ok": True, "result": {"skills": [{"name": "aegis-audit", "description": "audit"}]}}
        return {"ok": False}

    monkeypatch.setattr(orca_skills, "run_orca_json", _ok)
    listed = orca_skills.list_orca_skills(orca_home)
    names = {s["name"] for s in listed}
    assert "aegis-audit" in names
    assert {s["scope"] for s in listed} == {"global"}


def test_memories_skip_symlinked_shared_store(orca_home: Path, no_cli, tmp_path: Path):
    bot_dir = _make_bot(orca_home, "joseph", "Joseph")
    (bot_dir / "MEMORY.md").write_text("# Memory\n- a fact\n", encoding="utf-8")

    shared = tmp_path / "shared-memory"
    shared.mkdir()
    (shared / "shared-note.md").write_text("shared", encoding="utf-8")
    (bot_dir / "memory").symlink_to(shared, target_is_directory=True)

    local = bot_dir / "memory.local"
    local.mkdir()
    (local / "topic.md").write_text("local topic", encoding="utf-8")

    adapter = OrcaAdapter(home_dir=orca_home)
    memories = adapter.list_memories()
    ids = {m.id for m in memories}
    assert "orca-joseph-memory-md" in ids
    assert not any("shared-note" in i for i in ids)


def test_sessions_from_cli_chats(orca_home: Path, monkeypatch):
    _make_bot(orca_home, "joseph", "Joseph")

    def _ok(args, timeout=20.0):
        assert args[:2] == ["bot", "chats"]
        return {
            "ok": True,
            "result": {
                "bot": "Joseph",
                "chats": [
                    {
                        "id": "chat-1",
                        "title": "Home",
                        "lastActivityAt": 1798518474741,
                        "lastAsked": "done",
                        "lastSaid": "Confirmed.",
                        "home": True,
                        "closed": False,
                    }
                ],
            },
        }

    monkeypatch.setattr(orca_sessions, "run_orca_json", _ok)
    adapter = OrcaAdapter(home_dir=orca_home)

    sessions = adapter.list_sessions()
    assert len(sessions) == 1
    assert sessions[0]["id"] == "orca:joseph:chat-1"
    assert sessions[0]["project"] == "Joseph"

    exported = adapter.export_session("orca:joseph:chat-1")
    assert exported is not None
    assert exported.source_provider == "orca"
    assert exported.context.original_objective == "done"
    assert exported.metadata["transcript_available"] is False


def test_resume_session_reopens_chat(orca_home: Path, monkeypatch):
    _make_bot(orca_home, "joseph", "Joseph")
    calls = []

    def _ok(args, timeout=20.0):
        calls.append(args)
        if args[:3] == ["bot", "chats", "open"]:
            return {"ok": True, "result": {}}
        return {"ok": False}

    monkeypatch.setattr(orca_sessions, "run_orca_json", _ok)
    monkeypatch.setattr(orca_agents, "run_orca_json", _ok)
    monkeypatch.setattr(orca_adapter, "run_orca_json", _ok)
    adapter = OrcaAdapter(home_dir=orca_home)

    assert adapter.resume_session("orca:joseph:chat-1") is True
    assert ["bot", "chats", "open", "chat-1", "--bot", "Joseph"] in calls


def test_bot_resolution_helpers(orca_home: Path):
    _make_bot(orca_home, "joseph", "Joseph")
    assert [d.name for d in list_bot_dirs(orca_home)] == ["joseph"]
    assert resolve_bot_dir("Joseph", orca_home).name == "joseph"
    assert default_bot_dir(orca_home).name == "joseph"


def test_validate_warns_without_agent_extension(orca_home: Path, no_cli):
    adapter = OrcaAdapter(home_dir=orca_home)
    plain = CanonicalAgentDefinition(id="x", name="X", identity=AgentIdentity(role="r"))
    warnings = adapter.validate(plain)
    assert any("agent" in w for w in warnings)


def test_validate_warns_on_unmanaged_bot_collision(orca_home: Path, no_cli, definition):
    _make_bot(orca_home, "ops-bot", "Ops Bot")
    adapter = OrcaAdapter(home_dir=orca_home)
    warnings = adapter.validate(definition)
    assert any("adopt" in w for w in warnings)
