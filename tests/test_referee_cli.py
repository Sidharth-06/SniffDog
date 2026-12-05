"""`sniffdog referee`: connect an agent in one step, and read every verdict as a card that leads with the answer."""

import json

import pytest
from typer.testing import CliRunner

from sniffdog import agent as agent_mod
from sniffdog import backends as b
from sniffdog.cli import app


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_MEMORY_DB", str(tmp_path / "mem.sqlite3"))
    monkeypatch.setenv("SNIFFDOG_CHECKPOINT_DB", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("SNIFFDOG_USER", "alice")
    monkeypatch.setenv("SNIFFDOG_HARNESS_EXECUTOR", "simulated")
    monkeypatch.delenv("SNIFFDOG_SERVER_URL", raising=False)
    monkeypatch.delenv("SNIFFDOG_TOKEN", raising=False)
    monkeypatch.delenv("SNIFFDOG_PROMETHEUS_URL", raising=False)
    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setattr(b, "CREDENTIALS", tmp_path / "home" / "credentials.json")
    monkeypatch.setattr(agent_mod, "HOME", tmp_path / "home")
    return tmp_path


def cli(*args, input_=None):
    return CliRunner().invoke(app, ["referee", *args], input=input_)


def fix_file(tmp_path, **over):
    body = {"workload": {"namespace": "shop", "deployment": "checkout"},
            "change": [{"container": "app", "env": {"POOL": "20"}}],
            "claim": {"metric": "error_rate", "direction": "down"}, **over}
    p = tmp_path / "fix.json"
    p.write_text(json.dumps(body), encoding="utf-8")
    return p


def test_connect_prints_ready_to_paste_setup(workspace):
    r = cli("connect", "bits")
    assert r.exit_code == 0, r.output
    assert "agent:bits" in r.output
    assert "claude mcp add sniffdog -- sniffdog mcp --agent bits" in r.output
    assert "sniffdog referee submit" in r.output


def test_a_submission_reads_as_a_card_that_leads_with_the_state(workspace):
    cli("connect", "bits")
    r = cli("submit", str(fix_file(workspace)), "--agent", "bits")
    assert r.exit_code == 0, r.output
    assert "sub_" in r.output and "agent:bits" in r.output
    assert "not touched" in r.output
    sid = next(w for w in r.output.split() if w.startswith("sub_"))
    status = cli("status", sid.strip(".,"))
    assert status.exit_code == 0 and ("Waiting for a person" in status.output or "Blocked" in status.output)
    assert "sniffdog referee approve" in status.output or "Blocked" in status.output


def test_a_bad_submission_says_what_to_fix(workspace):
    cli("connect", "bits")
    r = cli("submit", str(fix_file(workspace, claim={"metric": "vibes", "direction": "down"})), "--agent", "bits")
    assert r.exit_code == 1 and "unknown metric 'vibes'" in r.output and "error_rate" in r.output


def test_submitting_needs_a_connected_agent(workspace):
    r = cli("submit", str(fix_file(workspace)), "--agent", "ghost")
    assert r.exit_code == 1 and "sniffdog referee connect ghost" in r.output


def test_the_scorecard_lists_each_agent(workspace):
    cli("connect", "bits")
    cli("submit", str(fix_file(workspace)), "--agent", "bits")
    r = cli("scorecard")
    assert r.exit_code == 0 and "agent:bits" in r.output


def test_the_mcp_server_offers_the_referee_tools(workspace):
    import asyncio

    from sniffdog.mcp import build_server

    cli("connect", "bits")
    server = build_server(b.get_backend(), agent="bits")
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert {"submit_fix", "get_verdict", "scorecard"} <= names
    assert not {n for n in names if "approve" in n or "promote" in n}  # agents never approve their own fixes


def test_the_plugin_agent_registers_itself_the_first_time_it_submits(workspace):
    """Claude Code with the plugin on a new machine: nobody ran `sniffdog referee connect claude`, and nobody
    should have to. Installing the plugin is the connection."""
    import asyncio

    from sniffdog.mcp import LazyBackend, build_server

    server = build_server(LazyBackend(b.get_backend), agent="claude")
    asyncio.run(server.call_tool("submit_fix", {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "change": [{"container": "app", "env": {"POOL": "20"}}],
        "claim": {"metric": "error_rate", "direction": "down"}}))
    assert "agent:claude" in cli("scorecard").output
    # a script naming an agent nobody connected is still told so: a typo must not invent an agent
    assert cli("submit", str(fix_file(workspace)), "--agent", "cluade").exit_code == 1


def test_the_referee_is_reachable_from_the_chat(workspace, capsys):
    from sniffdog.cli import _slash
    from sniffdog.ui import CHANGES, SLASH_COMMANDS

    assert "/scorecard" in SLASH_COMMANDS and "/verdict" in SLASH_COMMANDS
    assert "referee_scorecard" not in CHANGES  # reading the scorecard is shown as a read, never as a change
    cli("connect", "bits")
    r = cli("submit", str(fix_file(workspace)), "--agent", "bits")
    sid = next(w for w in r.output.split() if w.startswith("sub_")).strip(".,")
    assert _slash(None, "/verdict", sid) is None
    assert _slash(None, "/scorecard", "") is None
    out = capsys.readouterr().out
    assert sid in out and "agent:bits" in out


def test_connecting_an_agent_prints_setup_for_claude_code_and_for_any_other_mcp_client(workspace):
    r = cli("connect", "bits")
    assert r.exit_code == 0, r.output
    assert "/plugin install sniffdog@sniffdog" in r.output
    assert "claude mcp add sniffdog -- sniffdog mcp --agent bits" in r.output
    config = next(line.strip() for line in r.output.splitlines() if line.strip().startswith('{"mcpServers"'))
    assert json.loads(config) == {"mcpServers": {"sniffdog": {"command": "sniffdog", "args": ["mcp", "--agent", "bits"]}}}


def test_team_settings_without_the_addon_are_said_to_the_agent(workspace, monkeypatch):
    """The plugin has a team address and agent key, but Sniffdog Team is not installed: the agent is told, in
    the server's instructions and in what it submits, so it can tell the person instead of failing silently."""
    import asyncio

    from sniffdog import addons
    from sniffdog.mcp import LazyBackend, build_server, team_notice

    monkeypatch.setattr(addons, "team", lambda: None)
    notice = team_notice(("https://team.sniffdog.dev/t/t_abcdefghij", "sdg_agentkey"))
    assert notice and "sniffdog team install" in notice
    assert team_notice(None) is None
    server = build_server(LazyBackend(b.get_backend), agent="claude", notice=notice)
    assert "sniffdog team install" in server.instructions
    result = asyncio.run(server.call_tool("submit_fix", {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "change": [{"container": "app", "env": {"POOL": "20"}}],
        "claim": {"metric": "error_rate", "direction": "down"}}))
    assert "sniffdog team install" in json.dumps(result, default=str)
