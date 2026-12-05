"""Tool calls Sniffdog can trust (sniffdog/toolcheck.py)."""

import asyncio
import itertools

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from sniffdog import toolcheck
from sniffdog.agent import Session, build_agent, turn

from .test_agent import Policy, backend, fake_cluster  # noqa: F401  (backend is a fixture)

_ids = itertools.count()
SCHEMAS = {"k8s_get": {"type": "object", "properties": {"kind": {"type": "string"},
                                                        "namespace": {"type": "string", "default": "default"}},
                       "required": ["kind"]}}


@pytest.fixture(autouse=True)
def _own_record(monkeypatch, tmp_path):
    monkeypatch.setattr(toolcheck, "_path", lambda: tmp_path / "toolcheck.json")
    toolcheck._PENDING.clear()


@pytest.mark.parametrize("args, words", [
    ('{"kind": "pods"}{"kind": "deployments"}', "two tool calls"),
    ('{"kind": "pods"', "not valid JSON"),
    ({"kind": "pods<|im_end|>"}, "control token"),
    ({"kind": ":"}, "placeholder"),
    ({"namespace": "demo"}, "'kind' is a required property"),
    ({"kind": 5}, "is not of type 'string'"),
])
def test_a_broken_call_is_named(args, words):
    assert any(words in p for p in toolcheck.problems("k8s_get", args, SCHEMAS))


def test_a_good_call_passes_and_an_unknown_tool_is_left_to_the_agent():
    assert toolcheck.problems("k8s_get", {"kind": "pods", "namespace": "demo"}, SCHEMAS) == []
    assert toolcheck.problems("read_file", {"path": "/etc"}, SCHEMAS) == []


def call(tool, **args):
    return AIMessage(content="", tool_calls=[{"name": tool, "args": args, "id": f"c{next(_ids)}"}])


def test_a_broken_call_goes_back_to_the_model_before_it_runs(backend):  # noqa: F811
    asked, ran = [], []

    def decide(messages):
        last = messages[-1]
        if getattr(last, "type", "") == "tool":
            return AIMessage(content="checkout is OOMKilled.")
        if "could not run your last tool call" in str(last.content):
            asked.append(str(last.content))
            return call("k8s_get", kind="pods", namespace="demo")
        return call("k8s_get", namespace="demo")  # 'kind' is missing

    cluster = fake_cluster()
    real_get = cluster.get
    cluster.get = lambda *a, **k: (ran.append(a), real_get(*a, **k))[1]
    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=cluster), InMemorySaver())
    said = []
    asyncio.run(turn(agent, "t1", "why is checkout down?", approve=None, on_message=said.append))
    assert "'kind' is a required property" in asked[0]
    assert ran == [("pods", "demo")]  # only the corrected call ran
    assert said[-1] == "checkout is OOMKilled."
    toolcheck.record("unknown", 0, 0, flush=True)
    row = toolcheck._load().get("unknown") or {}
    assert row.get("calls") == 2 and row.get("bad") == 1


def test_an_unreliable_fallback_is_tried_last(tmp_path):
    toolcheck.record("groq:flaky", 20, 9, flush=True)
    toolcheck.record("openai:steady", 20, 0, flush=True)
    order, notes = toolcheck.order([("groq:flaky", object()), ("openai:steady", object())])
    assert [s for s, _ in order] == ["openai:steady", "groq:flaky"]
    assert "groq:flaky gets 45% of its tool calls wrong" in notes[0]


class Scripted(Policy):
    def bind_tools(self, tools, **kw):
        return self


def good_model(messages):
    q = str(messages[1].content)
    if getattr(messages[-1], "type", "") == "tool":
        return AIMessage(content="It was OOMKilled at its 64Mi memory limit.")
    if "Thanks" in q:
        return AIMessage(content="Glad to help.")
    if "50 log lines" in q:
        return call("k8s_logs", pod="checkout-7d9f8-x2k4q", namespace="demo", tail=50, previous=True)
    return call("k8s_get", kind="pods", namespace="demo")


def test_the_probe_measures_a_model_with_sniffdogs_own_tools():
    report = toolcheck.probe(Scripted(decide=good_model), "scripted:good")
    assert (report["ok"], report["of"]) == (4, 4), report
    assert toolcheck.last_probe("scripted:good")["ok"] == 4
    assert toolcheck.reliability("scripted:good") == 1.0

    def eager(messages):  # calls a tool even when thanked, and fills logs arguments wrong
        if getattr(messages[-1], "type", "") == "tool":
            return AIMessage(content="It was OOMKilled.")
        if "50 log lines" in str(messages[1].content):
            return call("k8s_logs", pod="checkout", namespace="demo")
        return call("k8s_get", kind="pods", namespace="demo")

    bad = toolcheck.probe(Scripted(decide=eager), "scripted:eager")
    assert bad["ok"] == 2
    assert "stays quiet when it needs none" in toolcheck.summary(bad)


def test_doctor_reports_the_measurement(monkeypatch):
    from sniffdog import doctor, llm

    monkeypatch.setattr(llm, "effective_chain", lambda env, cfg: ["scripted:good"])
    toolcheck.probe(Scripted(decide=good_model), "scripted:good")
    check = doctor.check_tool_calls(deep=False)
    assert check.ok is True and "tool calls 4/4" in check.detail
