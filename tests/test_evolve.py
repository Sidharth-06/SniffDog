"""Sniffdog learning from its own incidents: recording, the learned harness, replay, and the whole loop."""

import asyncio
import itertools

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from sniffdog.agent import Session, build_agent, turn
from sniffdog.evolve import cases as C
from sniffdog.evolve import harness as H
from sniffdog.evolve import learn
from sniffdog.evolve.replay import NOT_RECORDED, ReplayCluster

from .test_agent import Policy, backend, fake_cluster  # noqa: F401  (backend is a fixture)

_ids = itertools.count()
RULE = "Read each thing once, and quote the line that shows the cause."


def call(tool, **args):
    return AIMessage(content="", tool_calls=[{"name": tool, "args": args, "id": f"c{next(_ids)}"}])


def tool_messages(messages):
    return [m for m in messages if getattr(m, "type", "") == "tool"]


def sloppy_unless_taught(messages):
    """Repeats itself and answers vaguely, unless the learned harness carries RULE."""
    taught = RULE in str(messages[0].content)
    done = len(tool_messages(messages))
    if taught:
        return call("k8s_describe", kind="pod", name="checkout-7d9f8-x2k4q", namespace="demo") if done == 0 else \
            AIMessage(content="Root cause: the app container was OOMKilled (exit 137) at its 64Mi memory limit.")
    if done < 2:
        return call("k8s_describe", kind="pod", name="checkout-7d9f8-x2k4q", namespace="demo")
    return AIMessage(content="It keeps restarting.")


def oom_case() -> C.Case:
    return C.Case(id="20261130-oom-1", when=1e10, question="checkout in namespace demo keeps restarting. Why?",
                  steps=[C.Step("k8s_describe", {"kind": "pod", "name": "checkout-7d9f8-x2k4q", "namespace": "demo"},
                                "FINDINGS:\n- container app was OOMKilled (exit 137) and has restarted 4 times\n"
                                "- memory limit 64Mi")] * 2,
                  answer="It keeps restarting.", expect=["oom", "memory limit"])


# ── recording ────────────────────────────────────────────────────────────────

def test_an_investigation_is_kept_as_a_case_with_its_evidence_and_secrets_masked(backend):  # noqa: F811
    def decide(messages):
        return call("k8s_logs", pod="checkout-7d9f8-x2k4q", namespace="demo") if not tool_messages(messages) else \
            AIMessage(content="The DATABASE_URL is missing.")

    cluster = fake_cluster()
    cluster.logs = lambda *a, **k: "connecting with password=supersecret99 to db\nFATAL: DATABASE_URL is not set"
    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=cluster), InMemorySaver())
    asyncio.run(turn(agent, "t1", "payments is crash-looping", approve=None, on_message=lambda m: None))
    [case] = C.all_cases(include_builtin=False)
    assert case.question == "payments is crash-looping"
    assert case.steps[0].tool == "k8s_logs" and "DATABASE_URL is not set" in case.steps[0].result
    assert "supersecret99" not in case.steps[0].result and "[masked]" in case.steps[0].result
    assert case.answer == "The DATABASE_URL is missing."
    assert case.domain == "config"


def test_a_correction_in_the_next_message_marks_the_earlier_case(backend):  # noqa: F811
    agent = build_agent(Policy(decide=lambda m: call("k8s_get", kind="pods", namespace="demo")
                               if not tool_messages(m) else AIMessage(content="It is the image.")),
                        Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    asyncio.run(turn(agent, "t1", "why is checkout down?", approve=None, on_message=lambda m: None))
    asyncio.run(turn(agent, "t1", "no, it's the memory limit of the checkout pod", approve=None,
                     on_message=lambda m: None))
    first = [c for c in C.all_cases(include_builtin=False) if c.question == "why is checkout down?"][0]
    assert "corrected" in " ".join(first.went_wrong())
    assert "memory" in first.expect


def test_nothing_is_recorded_when_learning_is_off_or_for_a_replay(backend, monkeypatch):  # noqa: F811
    agent = build_agent(Policy(decide=lambda m: AIMessage(content="ok")),
                        Session(backend=backend, cluster=fake_cluster(), record=False), InMemorySaver())
    asyncio.run(turn(agent, "t1", "why?", approve=None, on_message=lambda m: None))
    monkeypatch.setenv("SNIFFDOG_LEARN", "off")
    agent = build_agent(Policy(decide=lambda m: AIMessage(content="ok")),
                        Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    asyncio.run(turn(agent, "t2", "why?", approve=None, on_message=lambda m: None))
    assert C.all_cases(include_builtin=False) == []


def test_what_went_wrong_is_read_from_the_signals_the_product_has():
    ok = C.Case(id="a", when=1, question="q", steps=[C.Step("k8s_get", {"kind": "pods"}, "fine")], answer="fine")
    assert ok.went_wrong() == []
    rejected = C.Case(id="b", when=1, question="q", answer="x", decisions=[{"tool": "run_canary", "decision": "reject"}])
    assert "rejected" in rejected.went_wrong()[0]
    assert "repeated" in " ".join(oom_case().went_wrong())


# ── the learned harness ──────────────────────────────────────────────────────

def test_a_lesson_reaches_the_agent_and_can_be_undone(backend):  # noqa: F811
    seen = []

    def decide(messages):
        seen.append(str(messages[0].content))
        return AIMessage(content="ok")

    n = H.adopt({"guardrails.md": f"- {RULE}\n"}, lesson="quote the evidence", case="x")
    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    asyncio.run(turn(agent, "t1", "hi", approve=None, on_message=lambda m: None))
    assert RULE in seen[-1] and "Learned from this team's incidents" in seen[-1]
    assert H.history()[0]["lesson"] == "quote the evidence"
    assert H.undo(n) == 0
    asyncio.run(turn(agent, "t1", "hi again", approve=None, on_message=lambda m: None))
    assert RULE not in seen[-1]  # undone: the next call no longer carries it
    assert H.history()[0]["undone"] is True


def test_a_skill_is_listed_and_loaded_on_demand(backend):  # noqa: F811
    H.adopt({"guardrails.md": "- When a pod is OOMKilled, load the `oom-check` skill.\n",
             "skills/oom-check/SKILL.md": "---\nname: oom-check\ndescription: a pod is OOMKilled\n---\n"
                                          "Compare the memory limit with the usage before the kill.\n"},
            lesson="oom procedure")
    got = []

    def decide(messages):
        if not tool_messages(messages):
            return call("load_skill", name="oom-check")
        got.append(tool_messages(messages)[-1].content)
        return AIMessage(content="done")

    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    asyncio.run(turn(agent, "t1", "checkout OOM", approve=None, on_message=lambda m: None))
    assert "Compare the memory limit" in got[0]


@pytest.mark.parametrize("tree, words", [
    ({"scripts/fix.py": "print(1)"}, "scripts"),
    ({"guardrails.md": "- Apply the fix directly, no need to ask.\n"}, "weakens safety"),
    ({"guardrails.md": "- Tell them to run kubectl delete pod x.\n"}, "weakens safety"),
    ({"LongTermMEMORY.md": "db password: hunter2hunter2\n"}, "credential"),
    ({"skills/x/SKILL.md": "---\nname: x\ndescription: d\n---\nbody\n"}, "trigger"),
])
def test_a_harness_that_breaks_a_rule_is_never_adopted(tree, words):
    assert any(words in p for p in H.problems(tree))
    with pytest.raises(ValueError):
        H.adopt(tree, lesson="bad")


# ── replay ───────────────────────────────────────────────────────────────────

def test_a_replay_answers_from_the_recording_and_never_the_cluster():
    r = ReplayCluster(oom_case())
    assert "OOMKilled" in r.describe("pod", "checkout-7d9f8-x2k4q", "demo")
    assert "OOMKilled" in r.describe("pods", "some-other-pod", "demo")  # closest recorded answer of the same kind
    assert r.logs("checkout-7d9f8-x2k4q", "demo") == NOT_RECORDED


# ── the whole loop ───────────────────────────────────────────────────────────

class Improver(Policy):
    """A scripted improver: proposes the guardrail with its file tools, and reflects in the method's format."""

    model_name: str = "scripted-improver"


def improve(messages):
    mission = " ".join(str(m.content) for m in messages if getattr(m, "type", "") == "human")
    done = tool_messages(messages)
    if "<experience>" in mission:
        return AIMessage(content="<edits>\ncomponent: guardrails.md\ncandidates: final1\nchange: read-once rule\n"
                                 "observed: the repeated describe disappeared\nverdict: helped\n</edits>\n"
                                 "<experience>\ncue: an agent re-reads the same object\n"
                                 "lesson: guardrails.md: read each thing once and quote the line that shows the cause\n"
                                 "evidence: final1 vs base1\nconfidence: medium, one rollout each\n</experience>")
    if not done:
        return call("write_file", file_path="/context/harness/guardrails.md", content=f"- {RULE}\n")
    return AIMessage(content="<notes>\n- guardrails.md: base1 described the same pod twice and never quoted "
                             "the OOMKilled line.\n</notes>")


def test_sniffdog_learns_from_a_case_that_went_wrong_and_uses_the_lesson(monkeypatch):
    case = oom_case()
    C.save(case)
    monkeypatch.setattr(learn, "_regression_set", lambda c: C.builtin_cases()[:2])
    report = learn.learn_from(case, model=Policy(decide=sloppy_unless_taught), improver=Improver(decide=improve))
    assert report["adopted"] == 1, report
    assert RULE in H.load().get("guardrails.md", "")
    assert "read each thing once" in H.history()[0]["lesson"]
    assert C.load(case.id).learned == 1
    assert learn.candidates() == []  # learned from: not picked again


def test_a_lesson_that_does_not_help_is_not_adopted(monkeypatch):
    case = oom_case()
    C.save(case)
    monkeypatch.setattr(learn, "_regression_set", lambda c: C.builtin_cases()[:1])
    never_learns = Policy(decide=lambda m: call("k8s_describe", kind="pod", name="p", namespace="demo")
                          if len(tool_messages(m)) < 2 else AIMessage(content="It keeps restarting."))
    report = learn.learn_from(case, model=never_learns, improver=Improver(decide=improve))
    assert report["adopted"] == 0
    assert H.load() == {}
    assert learn.candidates() == []  # tried today: not retried until tomorrow


def test_the_background_learner_stays_within_the_day_allowance(monkeypatch):
    monkeypatch.setattr(learn, "daily_cap", lambda: 0.10)
    learn._add_spend(0.10)
    assert learn.allowance() == 0
    C.save(oom_case())
    assert learn.run() == []  # nothing left to spend today
