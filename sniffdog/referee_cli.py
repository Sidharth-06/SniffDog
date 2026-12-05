"""`sniffdog referee`: let any AI agent submit fixes, and read every verdict as one card."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.markup import escape

referee_app = typer.Typer(help="Grade other agents' fixes: proven on a copy of the service before production.",
                          no_args_is_help=True)

EXAMPLE = {"workload": {"namespace": "shop", "deployment": "checkout"},
           "change": [{"container": "app", "env": {"POOL_SIZE": "20"}}],
           "claim": {"metric": "error_rate", "direction": "down", "min_effect_pct": 15}}


def _env():
    from .backends import get_backend
    from .cli import _run, console

    return _run(get_backend), console, _run


@referee_app.command()
def connect(name: str = typer.Argument(..., help="a short name for the agent, e.g. bits, seer, claude"),
            namespace: Optional[list[str]] = typer.Option(None, "--namespace", help="limit it to these namespaces")):
    """Register an agent and print ready-to-paste setup for it."""
    b, con, run = _env()
    agent = run(lambda: b.create_agent(name, namespace or None))
    handle = agent["handle"]
    short = handle.removeprefix("agent:")
    con.print(f"[ok]✓[/] connected [bold]{escape(handle)}[/]"
              + (f"  [muted](namespaces: {escape(', '.join(namespace))})[/]" if namespace else ""))
    if b.mode == "local":
        mcp_config = json.dumps({"mcpServers": {"sniffdog": {"command": "sniffdog",
                                                             "args": ["mcp", "--agent", short]}}})
        con.print("\n[bold]Claude Code[/]: install the plugin (it adds a guard that stops untested changes):")
        con.print("  /plugin marketplace add sniffdog-dev/sniffdog_plugin")
        con.print("  /plugin install sniffdog@sniffdog")
        con.print(f"  [muted]or only the tools:[/] claude mcp add sniffdog -- sniffdog mcp --agent {short}")
        con.print("\n[bold]Cursor, VS Code, Windsurf or any MCP client[/] on this machine: add this server to its "
                  "MCP settings")
        con.print(f"  {escape(mcp_config)}", soft_wrap=True)
        con.print("\n[bold]From a script[/]:")
        con.print(f"  sniffdog referee submit fix.json --agent {short}")
    else:
        server = b.server
        con.print(f"\n[bold]Its key[/] (shown once; store it in the agent's secret manager):\n  {agent['token']}")
        con.print("[muted]The agent's fixes run on the machine it runs on, with that machine's cluster access; the "
                  "key only shares its records with the team.[/]")
        mcp_config = json.dumps({"mcpServers": {"sniffdog": {
            "command": "sniffdog", "args": ["mcp"],
            "env": {"SNIFFDOG_SERVER_URL": server, "SNIFFDOG_AGENT_KEY": "<key>"}}}})
        con.print("\n[bold]Claude Code[/]: install the plugin, then set the team server URL and this key in its "
                  "options (/plugin, sniffdog, configure):")
        con.print("  /plugin marketplace add sniffdog-dev/sniffdog_plugin")
        con.print("  /plugin install sniffdog@sniffdog")
        con.print(f"  [muted]or only the tools:[/] claude mcp add sniffdog --env SNIFFDOG_SERVER_URL={server} "
                  "--env SNIFFDOG_AGENT_KEY=<key> -- sniffdog mcp")
        con.print("\n[bold]Cursor, VS Code, Windsurf or any MCP client[/]: add this server to its MCP settings")
        con.print(f"  {escape(mcp_config)}", soft_wrap=True)
        con.print("\n[bold]From a script[/] on a machine with cluster access:")
        con.print(f"  SNIFFDOG_SERVER_URL={server} SNIFFDOG_TOKEN=<key> sniffdog referee submit fix.json "
                  f"--agent {escape(short)}", soft_wrap=True)
    con.print("\n[bold]fix.json[/] [muted](only workload and change are required)[/]:")
    from rich.syntax import Syntax

    con.print(Syntax(json.dumps(EXAMPLE, indent=2), "json", theme="ansi_dark", background_color="default",
                     padding=(0, 2)))
    con.print("\n[muted]Agents can submit fixes; only a person can approve the test or the promotion.[/]")


def _card(b, con, run, sid: str) -> None:
    from .ui import verdict_card

    con.print(verdict_card(run(lambda: b.referee_view(sid))))


@referee_app.command()
def submit(path: Path = typer.Argument(..., exists=True, dir_okay=False, help="the fix as JSON (see `connect`)"),
           agent: Optional[str] = typer.Option(None, "--agent", help="which connected agent this fix is from")):
    """Submit a fix to be proven on a copy of the workload. Production is not touched."""
    b, con, run = _env()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        con.print(f"[red]error:[/] {escape(str(path))} is not valid JSON ({escape(str(e))})")
        raise typer.Exit(1) from None
    result = run(lambda: b.referee_submit(payload, agent))
    _card(b, con, run, result["submission_id"])
    claim = (result.get("defaults") or {}).get("claim")
    if claim:
        con.print(f"  [muted]no claim given: judging on {claim['metric'].replace('_', ' ')} going {claim['direction']} "
                  f"by at least {claim['min_effect_pct']:g}%[/]")
    git = result.get("git") or {}
    if git.get("branch"):
        con.print(f"  [muted]committed to its own branch {escape(git['branch'])}; nothing pushed until proven[/]")
    elif git.get("note"):
        con.print(f"  [muted]git: {escape(git['note'])}[/]")


@referee_app.command()
def status(submission_id: str):
    """A submission's verdict card."""
    b, con, run = _env()
    _card(b, con, run, submission_id)


@referee_app.command()
def approve(submission_id: str):
    """Gate 1: run the test on a copy, which receives live traffic. The deployment itself is not changed."""
    from .cli import _require_person

    _require_person("approving a test")
    b, con, run = _env()
    con.print("[muted]testing on a copy of the workload against an unchanged copy; both take live traffic…[/]")
    run(lambda: b.referee_approve(submission_id))
    _card(b, con, run, submission_id)


@referee_app.command()
def promote(submission_id: str):
    """Gate 2: send a proven fix to production (or open its pull request when Git owns the workload)."""
    from .cli import _require_person

    _require_person("promoting a fix")
    b, con, run = _env()
    run(lambda: b.referee_promote(submission_id))
    _card(b, con, run, submission_id)


@referee_app.command()
def reject(submission_id: str, reason: str = typer.Option(..., "--reason", help="why (recorded on the receipt)")):
    """Say no, before the test or after a proven test."""
    b, con, run = _env()
    run(lambda: b.referee_reject(submission_id, reason))
    _card(b, con, run, submission_id)


@referee_app.command()
def scorecard():
    """How each agent's fixes did when tested against an unchanged copy."""
    from .ui import scorecard_table

    b, con, run = _env()
    cards = run(b.referee_scorecard)
    if not cards:
        con.print("No submissions yet. Connect an agent with [accent]sniffdog referee connect <name>[/].")
        return
    con.print(scorecard_table(cards))
    con.print("[muted]score: lower bound of the proven rate (Wilson, 95%); it rises with evidence, not luck[/]")
