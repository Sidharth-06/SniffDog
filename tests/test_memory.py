"""What the agent remembers between sessions: notes about your systems, per cluster, kept on this machine."""

import asyncio

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from typer.testing import CliRunner

from sniffdog.agent import Session, build_agent, turn
from sniffdog.memory import Notes

from .test_agent import Policy, backend, call, fake_cluster, tool_results  # noqa: F401  (backend is a fixture)


@pytest.fixture()
def notes(tmp_path):
    return Notes(tmp_path / "notes.sqlite3")


def test_a_note_is_kept_per_cluster_and_general_notes_apply_everywhere(notes):
    notes.add("checkout is owned by the payments team", "prod")
    notes.add("never restart ledger between 09:00 and 17:00 UTC", "prod")
    notes.add("staging can be broken freely", "staging")
    notes.add("page the on-call lead before any database change")  # general
    prod = [n["text"] for n in notes.list("prod")]
    assert "checkout is owned by the payments team" in prod and "staging can be broken freely" not in prod
    assert "page the on-call lead before any database change" in prod  # general notes come along
    assert len(notes.list()) == 4


def test_saving_the_same_thing_twice_keeps_one_note_and_an_empty_note_is_refused(notes):
    first = notes.add("Checkout is owned by payments", "prod")
    again = notes.add("  checkout is owned by   payments ", "prod")
    assert again["id"] == first["id"] and len(notes.list("prod")) == 1
    with pytest.raises(ValueError):
        notes.add("   ", "prod")


def test_secrets_never_reach_the_note_file(notes, tmp_path):
    saved = notes.add("the orders db is postgres://app:hunter2@db:5432/orders", "prod")
    assert "hunter2" not in saved["text"]
    assert b"hunter2" not in (tmp_path / "notes.sqlite3").read_bytes()


def test_recall_finds_notes_by_their_words_best_match_first(notes):
    notes.add("checkout is owned by the payments team", "prod")
    notes.add("the payments team is paged through the #pay-oncall channel", "prod")
    notes.add("search runs in the discovery namespace", "prod")
    found = [n["text"] for n in notes.search("who owns checkout, payments?", "prod")]
    assert found[0] == "checkout is owned by the payments team" and len(found) == 2
    assert notes.search("billing", "prod") == [] and notes.search("", "prod") == []


def test_a_note_can_be_forgotten(notes):
    note = notes.add("checkout is owned by payments", "prod")
    assert notes.forget(note["id"]) is True and notes.list("prod") == []
    assert notes.forget("n_nope") is False


def test_the_agent_starts_a_session_knowing_what_it_was_told_before(backend, notes):  # noqa: F811
    notes.add("checkout is owned by the payments team", "prod")
    notes.add("staging can be broken freely", "staging")
    prompts = []

    def decide(messages):
        prompts.append(str(messages[0].content))
        return AIMessage(content="ok")

    session = Session(backend=backend, cluster=fake_cluster(), notes=notes, scope="prod")
    asyncio.run(turn(build_agent(Policy(decide=decide), session, InMemorySaver()), "t1", "hi", approve=None,
                     on_message=lambda m: None))
    assert "checkout is owned by the payments team" in prompts[0]
    assert "staging can be broken freely" not in prompts[0]  # another cluster's notes stay with that cluster
    assert "remember" in prompts[0]  # and it is told that it can keep new ones


def test_the_agent_can_save_a_note_and_find_it_again(backend, notes):  # noqa: F811
    seen = {}

    def decide(messages):
        res = tool_results(messages)
        if "remember" not in res:
            return call("remember", note="ledger must not be restarted in business hours")
        seen["saved"] = res["remember"]
        if "recall" not in res:
            return call("recall", query="can I restart ledger?")
        seen["found"] = res["recall"]
        return AIMessage(content="Noted.")

    session = Session(backend=backend, cluster=fake_cluster(), notes=notes, scope="prod")
    asyncio.run(turn(build_agent(Policy(decide=decide), session, InMemorySaver()), "t1", "remember this",
                     approve=None, on_message=lambda m: None))
    assert seen["saved"].startswith("remembered (n_") and "ledger must not be restarted" in seen["found"]
    assert [n["source"] for n in notes.list("prod")] == ["agent"]


def test_without_a_note_store_the_agent_has_no_memory_tools(backend):  # noqa: F811
    from sniffdog.agent import build_tools

    names = {t.__name__ for t in build_tools(Session(backend=backend, cluster=fake_cluster()))[0]}
    assert "remember" not in names and "recall" not in names


def test_notes_from_the_command_line_and_from_inside_the_chat(tmp_path, monkeypatch, capsys):
    import sniffdog.backends as b
    from sniffdog.cli import _slash, app

    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setenv("SNIFFDOG_KUBE_CONTEXT", "prod")
    runner = CliRunner()
    assert "Nothing remembered yet" in runner.invoke(app, ["memory"]).output
    added = runner.invoke(app, ["memory", "add", "checkout is owned by the payments team"])
    assert added.exit_code == 0 and "remembered" in added.output and "prod" in added.output
    assert runner.invoke(app, ["memory", "add", "use UTC in every report", "--everywhere"]).exit_code == 0
    listing = runner.invoke(app, ["memory"]).output
    assert "checkout is owned by the payments team" in listing and "everywhere" in listing
    note_id = next(word for word in listing.split() if word.startswith("n_"))
    assert runner.invoke(app, ["memory", "forget", note_id]).exit_code == 0
    assert runner.invoke(app, ["memory", "forget", "n_nope"]).exit_code == 1

    notes = Notes(tmp_path / "home" / "notes.sqlite3")
    assert _slash(None, "/remember", "the search team owns discovery", notes, "prod") is None
    assert _slash(None, "/memory", "", notes, "prod") is None
    out = capsys.readouterr().out
    assert "remembered" in out and "the search team owns discovery" in out
