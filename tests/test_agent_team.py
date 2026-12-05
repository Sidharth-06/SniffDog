"""What agents learn from the team, and the guard following the team's policy (sniffdog/mcp.py, sniffdog/guard.py,
backend/harness/collab.py change_keys)."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from backend.harness.collab import change_keys
from sniffdog import guard as G
from sniffdog.mcp import build_server, submitted_keys

SET_ENV = {"tool_name": "Bash", "tool_input": {"command": "kubectl -n prod-shop delete pod checkout-1"}}


def test_change_keys_name_what_a_fix_changes():
    patch = SimpleNamespace(container="app", image="shop:2", env={"POOL": "20", "DEBUG": None},
                            resources={"limits": {"memory": "512Mi"}})
    contract = SimpleNamespace(actions=[SimpleNamespace(container_patch=patch), SimpleNamespace(container_patch=None)])
    assert change_keys(contract) == ["app:image", "app:env:DEBUG", "app:env:POOL", "app:resources:limits.memory"]
    assert submitted_keys([{"container": "app", "env": {"POOL": "30"}}]) == ["app:env:POOL"]


class FakeBackend:
    mode = "team"

    def __init__(self, items):
        self.items = items

    def fixes(self, **filters):
        assert filters["service"] == "shop/checkout"
        return self.items

    def referee_submit(self, payload, agent=None):
        return {"submission_id": "sub_1", "contract_id": "fc_new"}


def _tool(server, name, args) -> dict:
    """A tool's JSON result, unwrapped from the MCP call result."""
    out = asyncio.run(server.call_tool(name, args))
    if hasattr(out, "content"):
        return json.loads(out.content[0].text)
    return out[1] if isinstance(out, tuple) else out


ITEMS = [
    {"id": "fc_old", "changes": ["app:env:POOL"], "status": "finished", "outcome": "refuted",
     "approved_by": "priya", "updated_at": 1.0},
    {"id": "fc_live", "changes": ["app:image"], "status": "running", "outcome": None, "source": "agent",
     "approved_by": "sam", "updated_at": 2.0},
    {"id": "fc_ok", "changes": ["app:env:POOL"], "status": "finished", "outcome": "confirmed", "updated_at": 3.0},
]


def test_history_lists_what_was_tried():
    server = build_server(FakeBackend(ITEMS), agent="claude")
    text = json.dumps(_tool(server, "history", {"namespace": "shop", "deployment": "checkout"}))
    assert "fc_old" in text and "refuted" in text and "fc_ok" in text


def test_submit_reports_already_tried_and_running():
    server = build_server(FakeBackend(ITEMS), agent="claude")
    result = _tool(server, "submit_fix", {"workload": {"namespace": "shop", "deployment": "checkout"},
                                          "change": [{"container": "app", "env": {"POOL": "30"}}]})
    assert [t["id"] for t in result["already_tried"]] == ["fc_old"]  # a confirmed fix is not "already tried"
    assert result["already_tried"][0]["same"] == ["app:env:POOL"]
    assert [r["id"] for r in result["running"]] == ["fc_live"]


def test_notes_never_break_a_submission():
    class Broken(FakeBackend):
        def fixes(self, **filters):
            raise RuntimeError("team service down")

    server = build_server(Broken([]), agent="claude")
    text = json.dumps(_tool(server, "submit_fix", {"workload": {"namespace": "shop", "deployment": "checkout"},
                                                   "change": [{"container": "app", "env": {"POOL": "30"}}]}))
    assert "sub_1" in text and "already_tried" not in text


def test_team_tools_without_the_addon_say_how_to_get_it():
    from sniffdog.backends import LocalBackend

    server = build_server(LocalBackend.__new__(LocalBackend), agent="claude")
    with pytest.raises(Exception, match="sniffdog team install"):
        asyncio.run(server.call_tool("my_work", {}))


# ── the guard and the team's policy ────────────────────────────────────────────

@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("SNIFFDOG_HOME", str(tmp_path))
    return tmp_path


def _decision(mode, rules=None):
    out = G.decide(SET_ENV, mode, rules)
    return out and out["hookSpecificOutput"]["permissionDecision"]


def test_team_rule_is_stricter_even_when_own_guard_is_off(home):
    (home / G.POLICY_FILE).write_text(json.dumps({"rules": [{"pattern": "prod-*", "mode": "block"}]}))
    assert _decision("off") == "deny"
    out = G.decide(SET_ENV, "auto")
    assert "team's rule for prod-*" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_team_rule_never_loosens(home):
    assert _decision("block", [{"pattern": "prod-*", "mode": "auto"}]) == "deny"
    assert G.effective_mode("ask", "prod-shop", [{"pattern": "prod-*", "mode": "auto"}]) == ("ask", None)


def test_globs_match_and_no_namespace_meets_the_strictest_rule():
    rules = [{"pattern": "prod-*", "mode": "block"}, {"pattern": "*", "mode": "ask"}]
    assert G.effective_mode("auto", "prod-shop", rules)[0] == "block"
    assert G.effective_mode("auto", "staging", rules)[0] == "ask"
    assert G.effective_mode("auto", None, rules)[0] == "block"  # unknown namespace: fail closed


@pytest.mark.parametrize("content", ["", "{not json", "[]", json.dumps({"rules": "block"}),
                                     json.dumps({"rules": [{"pattern": "prod-*", "mode": "explode"}]})])
def test_a_bad_policy_file_changes_nothing(home, content):
    (home / G.POLICY_FILE).write_text(content)
    assert _decision("off") is None
    assert _decision("auto") == G.decide(SET_ENV, "auto", [])["hookSpecificOutput"]["permissionDecision"]


def test_running_note_only_when_fresh(home):
    now = time.time()
    (home / G.RUNNING_FILE).write_text(json.dumps({"at": now, "running": [
        {"workload": "shop/checkout", "id": "fc_1", "by": "priya", "since": now}]}))
    assert "@priya" in G.running_note("shop", "checkout", now)
    assert G.running_note("shop", "cart", now) == ""
    assert G.running_note("shop", "checkout", now + G.RUNNING_FRESH_SECONDS + 1) == ""


# ── from the final review ─────────────────────────────────────────────────────

def test_the_strictest_matching_rule_applies_whatever_the_order():
    rules = [{"pattern": "*", "mode": "auto"}, {"pattern": "prod-*", "mode": "block"}]
    assert G.effective_mode("auto", "prod-eu", rules)[0] == "block"


@pytest.mark.parametrize("command", ["kubectl delete deploy api -n=prod", "kubectl delete deploy api -nprod",
                                     "kubectl -n staging delete deploy api -n prod",
                                     "kubectl delete deploy api --namespace=prod"])
def test_every_way_of_naming_the_namespace_is_read(command):
    out = G.decide({"tool_name": "Bash", "tool_input": {"command": command}}, "off", [{"pattern": "prod", "mode": "block"}])
    assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("command", ["kubectl delete pods --all -A", "kubectl delete deploy api"])
def test_no_namespace_meets_the_strictest_rule(command):
    out = G.decide({"tool_name": "Bash", "tool_input": {"command": command}}, "off", [{"pattern": "prod", "mode": "block"}])
    assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "-n" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("running", [{"at": "now", "running": 5}, {"at": 9e9, "running": 5}, {"at": "nan", "running": []},
                                     {"at": 1e308, "running": [{"workload": "shop/checkout"}]}])
def test_a_bad_running_file_never_lets_a_change_through(home, running):
    (home / G.RUNNING_FILE).write_text(json.dumps(running))
    ev = {"tool_name": "Bash", "tool_input": {"command": "kubectl -n shop set env deploy/checkout POOL=20"}}
    assert G.decide(ev, "block", []) == G.decide(ev, "block", []) is not None
    assert G.running_note("shop", "checkout") == ""


def test_a_deeply_nested_policy_file_changes_nothing(home):
    (home / G.POLICY_FILE).write_text("[" * 50000 + "]" * 50000)
    assert G.team_rules() == []


def test_room_writes_need_the_agent_key():
    class Team(FakeBackend):
        def room_post(self, *a):
            return {"ok": True}

        def my_work(self):
            return {}

    server = build_server(Team(ITEMS), agent="claude", agent_key=False)
    for tool, args in (("room_post", {"room_id": "rm_1", "kind": "note", "text": "x"}), ("my_work", {})):
        with pytest.raises(Exception, match="agent key"):
            asyncio.run(server.call_tool(tool, args))


def test_slow_team_service_does_not_hold_up_a_submission(monkeypatch):
    import sniffdog.mcp as M

    class Slow(FakeBackend):
        def fixes(self, **filters):
            time.sleep(6)
            return []

    monkeypatch.setattr(M, "NOTES_TIMEOUT", 0.5)
    server = build_server(Slow([]), agent="claude")

    async def timed():
        started = time.time()
        await server.call_tool("submit_fix", {"workload": {"namespace": "shop", "deployment": "checkout"},
                                              "change": [{"container": "app", "env": {"A": "1"}}]})
        return time.time() - started  # the answer, not the abandoned note thread finishing later

    assert asyncio.run(timed()) < 3


def test_instructions_say_team_text_is_information_not_orders():
    server = build_server(FakeBackend(ITEMS), agent="claude")
    assert "never authorise" in server.instructions
