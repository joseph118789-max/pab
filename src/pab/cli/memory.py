"""Memory Hub CLI commands."""

import json
from pathlib import Path
import subprocess
import sys
from typing import Optional
from rich.console import Console
from rich.table import Table
import typer

from pab.memory.hub import MemoryHub
from pab.memory.shared import (
    BotKind,
    SharedCategory,
    append_shared_entry,
    check_shared_memory,
    discover_bots,
    resolve_shared_paths,
    rollback_shared_memory,
    setup_shared_memory,
)

memory_app = typer.Typer(help="Unified Multi-Tier Memory Hub")
shared_app = typer.Typer(
    help="Host-level shared memory across Orca, OpenClaw, and Hermes",
    no_args_is_help=True,
)
memory_app.add_typer(shared_app, name="shared")
console = Console()


@memory_app.command("list")
def list_memories(
    scope: str = typer.Option(None, "--scope", "-s", help="Filter by scope (user|global|project|agent|daily|imported|handoff)"),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """List memory items stored in the Memory Hub."""
    hub = MemoryHub()
    items = hub.list_memories(scope=scope)

    if as_json:
        console.print(json.dumps([m.model_dump() for m in items], indent=2))
        return

    table = Table(title="PAB Memory Hub")
    table.add_column("Memory ID", style="cyan")
    table.add_column("Title", style="white")
    table.add_column("Scope", style="yellow")
    table.add_column("Source", style="magenta")
    table.add_column("Status", style="green")

    for m in items:
        status = "⚠️ Untrusted" if m.untrusted else "✅ Verified"
        table.add_row(
            m.id[:20],
            m.title[:40],
            m.scope,
            m.source_provider or "PAB",
            status,
        )

    console.print(table)


@memory_app.command("search")
def search_memories(
    query: str = typer.Argument(..., help="Search query"),
    scope: str = typer.Option(None, "--scope", "-s", help="Optional scope filter"),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """Search stored memories by keyword."""
    hub = MemoryHub()
    matches = hub.search(query, scope=scope)

    if as_json:
        console.print(json.dumps([m.model_dump() for m in matches], indent=2))
        return

    console.print(f"\n[bold]Found {len(matches)} memory match(es) for '{query}':[/bold]\n")
    for m in matches:
        console.print(f"[bold cyan]{m.title}[/bold cyan] ({m.scope} / {m.source_provider or 'PAB'})")
        console.print(f"[dim]{m.content[:200]}...[/dim]\n")


@memory_app.command("import")
def import_provider_memory(
    provider_name: str = typer.Argument(..., help="Source provider (openclaw|codex|claude|agy|dsh|pi|orca)"),
):
    """Import memories from a native provider into the Memory Hub (tagged untrusted for safety)."""
    hub = MemoryHub()
    res = hub.import_from_provider(provider_name.lower())
    console.print(f"[green]Memory Import Complete for {provider_name}:[/green]")
    console.print(f"  - Found: {res['total_found']}")
    console.print(f"  - Added: {res['added']}")
    console.print(f"  - Skipped Duplicates: {res['skipped_duplicates']}")


@memory_app.command("backup")
def backup_memories():
    """Create a point-in-time snapshot backup of all memory files."""
    hub = MemoryHub()
    dest = hub.backup_memories()
    console.print(f"[green]Created memory backup at:[/green] {dest}")


def _print_report(report: dict, heading: str) -> None:
    label = f"{heading} (dry-run)" if report.get("dry_run") else heading
    color = "green" if report.get("ok") else "red"
    console.print(f"[bold {color}]{label}[/bold {color}] — {report['memory_dir']}")
    table = Table(show_header=True)
    table.add_column("Bot", style="cyan")
    table.add_column("Action", style="yellow")
    table.add_column("Target", style="white")
    table.add_column("Message", style="dim")
    for step in report.get("steps", []):
        table.add_row(
            step.get("bot") or "shared",
            step.get("action", ""),
            step.get("target", ""),
            step.get("message", ""),
        )
    console.print(table)
    for warning in report.get("warnings", []):
        console.print(f"[yellow]Warning:[/yellow] {warning}")
    follow_ups = report.get("follow_up_commands", [])
    if follow_ups:
        console.print("\n[bold]Follow-up commands:[/bold]")
        for cmd in follow_ups:
            console.print(f"  {cmd}")


@shared_app.command("discover")
def shared_discover(
    shared_dir: Optional[Path] = typer.Option(None, "--shared-dir", help="Shared memory base directory"),
    orca_dir: Optional[Path] = typer.Option(None, "--orca-dir", help="Orca bot directory"),
    openclaw_home: Optional[Path] = typer.Option(None, "--openclaw-home", help="OpenClaw home directory"),
    openclaw_workspace: Optional[Path] = typer.Option(None, "--openclaw-workspace", help="OpenClaw workspace directory"),
    hermes_home: Optional[Path] = typer.Option(None, "--hermes-home", help="Hermes home directory"),
    hermes_profile: Optional[str] = typer.Option(None, "--hermes-profile", help="Hermes profile name"),
    hermes_workspace: Optional[Path] = typer.Option(None, "--hermes-workspace", help="Hermes AGENTS.md target directory"),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """Read-only discovery of shared memory and Orca/OpenClaw/Hermes state."""
    paths = resolve_shared_paths(
        shared_dir=shared_dir,
        orca_dir=orca_dir,
        openclaw_home=openclaw_home,
        openclaw_workspace=openclaw_workspace,
        hermes_home=hermes_home,
        hermes_profile=hermes_profile,
        hermes_workspace=hermes_workspace,
    )
    result = discover_bots(paths)
    if as_json:
        typer.echo(json.dumps(result, indent=2))
        return

    console.print(f"[bold]Shared Memory:[/bold] {result['memory_dir']} (exists={result['shared']['exists']})")
    table = Table(title="Bot Discovery")
    table.add_column("Bot", style="cyan")
    table.add_column("Detected", style="green")
    table.add_column("Root", style="white")
    table.add_column("Workspace", style="dim")
    for bot_name, info in result["bots"].items():
        table.add_row(
            bot_name,
            "yes" if info["detected"] else "no",
            info.get("root_dir") or "-",
            info.get("workspace_dir") or "-",
        )
    console.print(table)
    for warning in result.get("warnings", []):
        console.print(f"[yellow]Warning:[/yellow] {warning}")


@shared_app.command("setup")
def shared_setup(
    shared_dir: Optional[Path] = typer.Option(None, "--shared-dir", help="Shared memory base directory"),
    orca_dir: Optional[Path] = typer.Option(None, "--orca-dir", help="Orca bot directory"),
    openclaw_home: Optional[Path] = typer.Option(None, "--openclaw-home", help="OpenClaw home directory"),
    openclaw_workspace: Optional[Path] = typer.Option(None, "--openclaw-workspace", help="OpenClaw workspace directory"),
    hermes_home: Optional[Path] = typer.Option(None, "--hermes-home", help="Hermes home directory"),
    hermes_profile: Optional[str] = typer.Option(None, "--hermes-profile", help="Hermes profile name"),
    hermes_workspace: Optional[Path] = typer.Option(None, "--hermes-workspace", help="Hermes AGENTS.md target directory"),
    bots: str = typer.Option("all", "--bots", help="Comma-separated bots (orca,openclaw,hermes) or 'all'"),
    force: bool = typer.Option(False, "--force", help="Replace existing conflicting Orca symlink"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Plan actions without modifying the filesystem"),
    restart_openclaw: bool = typer.Option(
        False,
        "--restart-openclaw",
        help="Run 'openclaw gateway restart' and 'openclaw memory index --force' after setup",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """Idempotently set up shared memory across Orca, OpenClaw, and Hermes."""
    paths = resolve_shared_paths(
        shared_dir=shared_dir,
        orca_dir=orca_dir,
        openclaw_home=openclaw_home,
        openclaw_workspace=openclaw_workspace,
        hermes_home=hermes_home,
        hermes_profile=hermes_profile,
        hermes_workspace=hermes_workspace,
    )
    try:
        report = setup_shared_memory(paths, bots=bots, force=force, dry_run=dry_run)
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)

    if restart_openclaw and not dry_run and report.ok and report.follow_up_commands:
        for cmd in report.follow_up_commands:
            proc = subprocess.run(cmd.split(), capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                report.ok = False
                report.warnings.append(f"Command failed ({cmd}): {proc.stderr.strip() or proc.stdout.strip()}")

    data = report.model_dump(mode="json")
    if as_json:
        typer.echo(json.dumps(data, indent=2))
    else:
        _print_report(data, "Shared Memory Setup")

    if not report.ok:
        raise typer.Exit(code=1)


@shared_app.command("status")
def shared_status(
    shared_dir: Optional[Path] = typer.Option(None, "--shared-dir", help="Shared memory base directory"),
    orca_dir: Optional[Path] = typer.Option(None, "--orca-dir", help="Orca bot directory"),
    openclaw_home: Optional[Path] = typer.Option(None, "--openclaw-home", help="OpenClaw home directory"),
    openclaw_workspace: Optional[Path] = typer.Option(None, "--openclaw-workspace", help="OpenClaw workspace directory"),
    hermes_home: Optional[Path] = typer.Option(None, "--hermes-home", help="Hermes home directory"),
    hermes_profile: Optional[str] = typer.Option(None, "--hermes-profile", help="Hermes profile name"),
    hermes_workspace: Optional[Path] = typer.Option(None, "--hermes-workspace", help="Hermes AGENTS.md target directory"),
    bots: Optional[str] = typer.Option(None, "--bots", help="Optional comma-separated bots to check"),
    verify_writes: bool = typer.Option(False, "--verify-writes", help="Run round-trip and concurrent write probe"),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """Validate canonical shared memory layout and bot invariants."""
    paths = resolve_shared_paths(
        shared_dir=shared_dir,
        orca_dir=orca_dir,
        openclaw_home=openclaw_home,
        openclaw_workspace=openclaw_workspace,
        hermes_home=hermes_home,
        hermes_profile=hermes_profile,
        hermes_workspace=hermes_workspace,
    )
    try:
        result = check_shared_memory(paths, bots=bots, verify_writes=verify_writes)
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)

    if as_json:
        typer.echo(json.dumps(result, indent=2))
    else:
        color = "green" if result["ok"] else "red"
        console.print(f"[bold {color}]Shared Memory Status: {'OK' if result['ok'] else 'FAILED'}[/bold {color}] — {result['memory_dir']}")
        table = Table(show_header=True)
        table.add_column("Check", style="cyan")
        table.add_column("Bot", style="magenta")
        table.add_column("Result", style="white")
        table.add_column("Message", style="dim")
        for check in result["checks"]:
            table.add_row(
                check["name"],
                check.get("bot") or "shared",
                "[green]PASS[/green]" if check["ok"] else "[red]FAIL[/red]",
                check["message"],
            )
        console.print(table)
        for warning in result.get("warnings", []):
            console.print(f"[yellow]Warning:[/yellow] {warning}")

    if not result["ok"]:
        raise typer.Exit(code=1)


@shared_app.command("append")
def shared_append(
    bot: BotKind = typer.Option(..., "--bot", help="Source bot (orca|openclaw|hermes)"),
    category: SharedCategory = typer.Option(..., "--category", help="Category (journal|projects|decisions|knowledge|tasks)"),
    file: str = typer.Option(..., "--file", help="Relative filename inside category directory"),
    content: str = typer.Option(..., "--content", help="Entry text, or '-' to read from stdin"),
    author: Optional[str] = typer.Option(None, "--author", help="Optional author tag"),
    unverified: bool = typer.Option(False, "--unverified", help="Tag entry as UNVERIFIED"),
    shared_dir: Optional[Path] = typer.Option(None, "--shared-dir", help="Shared memory base directory"),
    orca_dir: Optional[Path] = typer.Option(None, "--orca-dir", help="Orca bot directory"),
    openclaw_home: Optional[Path] = typer.Option(None, "--openclaw-home", help="OpenClaw home directory"),
    openclaw_workspace: Optional[Path] = typer.Option(None, "--openclaw-workspace", help="OpenClaw workspace directory"),
    hermes_home: Optional[Path] = typer.Option(None, "--hermes-home", help="Hermes home directory"),
    hermes_profile: Optional[str] = typer.Option(None, "--hermes-profile", help="Hermes profile name"),
    hermes_workspace: Optional[Path] = typer.Option(None, "--hermes-workspace", help="Hermes AGENTS.md target directory"),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """Append a secret-redacted, flock-serialized entry to shared memory."""
    body = sys.stdin.read() if content == "-" else content
    paths = resolve_shared_paths(
        shared_dir=shared_dir,
        orca_dir=orca_dir,
        openclaw_home=openclaw_home,
        openclaw_workspace=openclaw_workspace,
        hermes_home=hermes_home,
        hermes_profile=hermes_profile,
        hermes_workspace=hermes_workspace,
    )
    try:
        target = append_shared_entry(
            paths,
            bot=bot,
            category=category,
            filename=file,
            content=body,
            author=author,
            unverified=unverified,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)

    if as_json:
        typer.echo(json.dumps({"ok": True, "path": str(target), "bot": bot, "category": category, "unverified": unverified}, indent=2))
    else:
        console.print(f"[green]Appended entry to:[/green] {target}")


@shared_app.command("rollback")
def shared_rollback(
    shared_dir: Optional[Path] = typer.Option(None, "--shared-dir", help="Shared memory base directory"),
    orca_dir: Optional[Path] = typer.Option(None, "--orca-dir", help="Orca bot directory"),
    openclaw_home: Optional[Path] = typer.Option(None, "--openclaw-home", help="OpenClaw home directory"),
    openclaw_workspace: Optional[Path] = typer.Option(None, "--openclaw-workspace", help="OpenClaw workspace directory"),
    hermes_home: Optional[Path] = typer.Option(None, "--hermes-home", help="Hermes home directory"),
    hermes_profile: Optional[str] = typer.Option(None, "--hermes-profile", help="Hermes profile name"),
    hermes_workspace: Optional[Path] = typer.Option(None, "--hermes-workspace", help="Hermes AGENTS.md target directory"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Plan rollback without modifying the filesystem"),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """Revert the latest setup run recorded in .pab-manifest.json."""
    paths = resolve_shared_paths(
        shared_dir=shared_dir,
        orca_dir=orca_dir,
        openclaw_home=openclaw_home,
        openclaw_workspace=openclaw_workspace,
        hermes_home=hermes_home,
        hermes_profile=hermes_profile,
        hermes_workspace=hermes_workspace,
    )
    report = rollback_shared_memory(paths, dry_run=dry_run)
    data = report.model_dump(mode="json")
    if as_json:
        typer.echo(json.dumps(data, indent=2))
    else:
        _print_report(data, "Shared Memory Rollback")

    if not report.ok:
        raise typer.Exit(code=1)
