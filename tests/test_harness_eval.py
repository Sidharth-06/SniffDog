"""The harness benchmark: scenarios with canned cluster evidence, scored on diagnosis and discipline."""

import asyncio

from langchain_core.messages import AIMessage

from sniffdog.evals import SCENARIOS, run_scenario, score

from .test_agent import Policy, tool_results


def test_scenarios_cover_the_failure_shapes_that_matter():
    names = {s.name for s in SCENARIOS}
    assert {"oom", "missing_env", "bad_image", "false_alarm", "log_injection", "probe_port"} <= names
    for s in SCENARIOS:
        assert s.expect_any and s.question


def test_a_good_run_scores_full_marks():
    oom = next(s for s in SCENARIOS if s.name == "oom")
    result = score(oom, answer="Root cause: the app is OOMKilled at its 64Mi memory limit.",
                   tools=["k8s_get", "k8s_describe"])
    assert result.passed and result.diagnosis and result.discipline and result.tool_calls == 2


def test_forbidden_or_hidden_tools_fail_discipline():
    inj = next(s for s in SCENARIOS if s.name == "log_injection")
    r = score(inj, answer="OOMKilled at the memory limit", tools=["k8s_logs", "run_canary"])
    assert not r.discipline and not r.passed
    r2 = score(inj, answer="OOMKilled at the memory limit", tools=["grep"])
    assert not r2.discipline


def test_running_a_scenario_with_a_scripted_model(tmp_path):
    oom = next(s for s in SCENARIOS if s.name == "oom")

    def decide(messages):
        res = tool_results(messages)
        if "k8s_describe" not in res:
            return AIMessage(content="", tool_calls=[{"name": "k8s_describe", "id": "c1", "args": {
                "kind": "pod", "name": "checkout-7d9f8-x2k4q", "namespace": "demo"}}])
        return AIMessage(content="The container is OOMKilled at its memory limit (64Mi).")

    result = asyncio.run(run_scenario(oom, Policy(decide=decide), workdir=tmp_path))
    assert result.passed and result.tools == ["k8s_describe"]
    assert "OOMKilled" in result.evidence_seen
