"""The referee: any agent's fix becomes a pre-registered, guard-railed contract, graded by the causal canary."""

import asyncio

import pytest
from pydantic import ValidationError

from backend.harness import FixHarness, FixMemory, Outcome
from backend.harness.causal import CausalConfig
from backend.harness.collab import Workspace
from backend.harness.contract import ContainerPatch, Evidence
from backend.harness.referee import Claim, Locked, Referee, Refused, Submission, known_metrics
from backend.harness.signature import IncidentSignature

from .harness_helpers import RealishExecutor


def run(coro):
    return asyncio.run(coro)


class Metrics:
    def __init__(self, names=("error_rate", "p99_latency", "restart_count", "memory_usage")):
        self.names = list(names)

    def list_metrics(self, entity):
        return self.names

    async def read(self, entity, metric):
        return 1.0 if metric in self.names else None


def referee(metrics=None, containers=("app", "sidecar")):
    memory = FixMemory()
    ex = RealishExecutor()
    ex.seed("shop", "checkout", containers=containers)
    h = FixHarness(memory, [], metrics or Metrics(), ex, causal=CausalConfig())
    ws = Workspace(memory)
    agent, _ = ws.create_agent("bits")
    return Referee(h, workspace=ws), agent


def sub(**kw):
    base = {"workload": {"namespace": "shop", "deployment": "checkout"},
            "change": [ContainerPatch(container="app", env={"POOL": "20"})]}
    return Submission(**{**base, **kw})


def test_submission_becomes_an_agent_contract_with_guardrails():
    ref, agent = referee()
    r = run(ref.submit(sub(), agent))
    c = ref.harness.memory.get_attempt(r["contract_id"]).contract
    assert c.source == "agent" and c.source_ref == "agent:bits"
    assert r["status"] == "awaiting_approval" and r["verification"] == "causal"
    assert r["defaults"]["claim"]["metric"] == "error_rate" and r["production_touched"] is False
    assert {a.metric for a in c.abort_if} == set(r["guardrails"]["checked"]) == {"error_rate", "p99_latency", "restart_count"}
    assert c.expectations[0].metric == "error_rate" and c.expectations[0].comparator.value == "drop_pct"


def test_missing_guardrail_metrics_are_reported_not_skipped_silently():
    ref, agent = referee(Metrics(("error_rate",)))
    r = run(ref.submit(sub(), agent))
    assert r["guardrails"]["unchecked"] == ["p99_latency", "restart_count"]


def test_second_submission_on_same_deployment_is_refused():
    ref, agent = referee()
    first = run(ref.submit(sub(), agent))
    with pytest.raises(Locked) as e:
        run(ref.submit(sub(), agent))
    assert e.value.active_id == first["submission_id"]


def test_unknown_metric_in_claim_is_refused():
    with pytest.raises(ValidationError, match="error_rate"):
        Claim(metric="vibes", direction="down")
    assert "error_rate" in known_metrics()


def test_unknown_container_is_refused_with_the_real_names():
    ref, agent = referee()
    with pytest.raises(Refused, match="it has: app, sidecar"):
        run(ref.submit(sub(change=[ContainerPatch(container="web", image="x:1")]), agent))


def test_secret_env_is_refused_by_policy():
    ref, agent = referee()
    with pytest.raises(Refused, match="DB_PASSWORD"):
        run(ref.submit(sub(change=[ContainerPatch(container="app", env={"DB_PASSWORD": "x"})]), agent))


def test_no_metric_to_judge_on_asks_for_a_claim():
    ref, agent = referee(Metrics(("memory_usage",)))
    with pytest.raises(Refused, match="add a claim"):
        run(ref.submit(sub(), agent))


def test_unclonable_workload_is_blocked_by_default(monkeypatch):
    ref, agent = referee()
    ref.harness.executor.unsafe_to_clone[("shop", "checkout")] = ["no Service selects it"]
    r = run(ref.submit(sub(), agent))
    assert r["status"] == "blocked" and "no Service selects it" in r["reason"]
    assert r["production_touched"] is False
    # a blocked submission does not hold the lock
    ref.harness.executor.unsafe_to_clone.clear()
    assert run(ref.submit(sub(), agent))["status"] == "awaiting_approval"


def test_opted_in_namespace_falls_back_to_before_after(monkeypatch):
    monkeypatch.setenv("SNIFFDOG_REFEREE_FALLBACK_NAMESPACES", "shop")
    ref, agent = referee()
    ref.harness.executor.unsafe_to_clone[("shop", "checkout")] = ["no Service selects it"]
    r = run(ref.submit(sub(), agent))
    assert r["status"] == "awaiting_approval" and r["verification"] == "canary"


def test_agent_attempts_do_not_feed_memory():
    ref, agent = referee()
    r = run(ref.submit(sub(), agent))
    mem = ref.harness.memory
    mem.record_outcome(r["contract_id"], Outcome.CONFIRMED, Evidence.CAUSAL, {})
    c = mem.get_attempt(r["contract_id"]).contract
    sig = IncidentSignature.from_prediction(mem.get_prediction(c.incident_id))
    assert mem.recall(sig) == []
    assert mem.class_stats(c.fix_class).trials == 0


def test_without_a_causal_canary_on_the_server_submissions_are_blocked():
    ref, agent = referee()
    ref.harness.causal = None
    r = run(ref.submit(sub(), agent))
    assert r["status"] == "blocked" and "controlled canary is turned off" in r["reason"]


# ── two gates: the canary verdict grades the agent; production needs a second approval ──────────

def live_referee(scenario):
    from .test_causal_canary import rig

    h, ex, mem, _ = rig(scenario)
    ws = Workspace(mem)
    agent, _ = ws.create_agent("bits")
    ref = Referee(h, workspace=ws)
    s = run(ref.submit(sub(claim=Claim(metric="memory_usage", direction="down", min_effect_pct=15)), agent))
    return ref, ex, s


def test_confirmed_agent_canary_stops_before_production():
    ref, ex, s = live_referee("real_fix")
    r = run(ref.approve(s["submission_id"], by="alice"))
    assert r["outcome"] == "confirmed" and r["evidence"] == "causal", r
    assert r["production_touched"] is False and ex.applied == [] and ex.arms == {}
    assert ref.store.get(s["submission_id"])["status"] == "confirmed"


def test_promotion_applies_and_is_recorded_separately():
    ref, ex, s = live_referee("real_fix")
    run(ref.approve(s["submission_id"], by="alice"))
    p = run(ref.promote(s["submission_id"], approved_by="alice"))
    assert p["promotion"] == "applied" and p["production_touched"] is True, p
    assert [a.kind.value for a in ex.applied] == ["patch_container"]
    row = ref.store.get(s["submission_id"])
    assert row["promotion"] == "applied" and row["promotion_contract_id"] == row["contract_id"] + "-p"
    assert row["status"] == "confirmed"  # the grade stays the canary verdict


def test_cannot_promote_an_unproven_fix():
    from backend.harness.referee import NotPromotable

    ref, ex, s = live_referee("harmful")
    r = run(ref.approve(s["submission_id"], by="alice"))
    assert r["outcome"] == "aborted" and ex.applied == []
    with pytest.raises(NotPromotable):
        run(ref.promote(s["submission_id"], approved_by="alice"))


def test_rejected_promotion_is_recorded():
    ref, ex, s = live_referee("real_fix")
    run(ref.approve(s["submission_id"], by="alice"))
    assert run(ref.reject_promotion(s["submission_id"], reason="change freeze", by="bob"))["promotion"] == "rejected"
    assert ex.applied == []


def test_an_agent_fix_that_cannot_be_split_is_blocked_not_run_on_production():
    ref, ex, s = live_referee("real_fix")
    ex.unsafe_to_clone[("shop", "checkout")] = ["no Service selects it"]
    r = run(ref.approve(s["submission_id"], by="alice"))
    assert r["outcome"] == "blocked" and "Production was not touched" in r["detail"]
    assert ex.applied == []


def test_agent_fixes_are_never_auto_approved():
    from backend.harness import AutonomyPolicy

    ref, ex, s = live_referee("real_fix")
    ref.harness.autonomy = AutonomyPolicy(max_level="canary_auto", min_confirmed=0, min_lower_bound=0.0,
                                          allowed_risk=frozenset({"low", "medium"}))
    report = run(ref.harness.execute(s["contract_id"]))
    assert report.status == "awaiting_approval" and ex.applied == []


def test_rejecting_before_the_test_records_a_rejection():
    ref, ex, s = live_referee("real_fix")
    r = run(ref.reject(s["submission_id"], reason="not during the sale", by="bob"))
    assert r["status"] == "rejected" and ex.applied == [] and ex.arms == {}
    assert ref.harness.memory.get_attempt(s["contract_id"]).outcome.value == "rejected"
    # a rejected submission releases the workload for the next one
    assert ref.store.active_for("shop", "checkout") is None


def test_rejecting_after_the_test_declines_promotion():
    ref, ex, s = live_referee("real_fix")
    run(ref.approve(s["submission_id"], by="alice"))
    assert run(ref.reject(s["submission_id"], reason="change freeze", by="bob"))["promotion"] == "rejected"


# ── verdicts people can read, signed callbacks, receipts, scorecard ─────────────────────────────

def test_a_proven_verdict_leads_with_one_plain_sentence():
    ref, ex, s = live_referee("real_fix")
    r = run(ref.approve(s["submission_id"], by="alice"))
    v = r["verdict"]
    assert v["sentence"].startswith("Proven: memory use fell"), v["sentence"]
    assert "against an unchanged copy" in v["sentence"] and v["sentence"].endswith("Your deployment is not changed yet.")
    assert v["words"] == "proven" and v["outcome"] == "confirmed" and v["evidence"] == "causal"
    assert v["effect_pct"] > 30 and v["ci_pct"][0] > 0 and v["production_touched"] is False
    p = run(ref.promote(s["submission_id"], approved_by="alice"))
    assert p["verdict"]["production_touched"] is True and "Promoted to production" in p["verdict"]["sentence"]


def test_a_harmful_fix_reads_made_things_worse():
    ref, ex, s = live_referee("harmful")
    v = run(ref.approve(s["submission_id"], by="alice"))["verdict"]
    assert v["sentence"].startswith("Made things worse:") and v["sentence"].endswith("Your deployment was not changed.")
    assert v["words"] == "made things worse"


def test_a_blocked_submission_reads_blocked():
    ref, agent = referee()
    ref.harness.executor.unsafe_to_clone[("shop", "checkout")] = ["no Service selects it"]
    s = run(ref.submit(sub(), agent))
    v = ref.view(s["submission_id"])
    assert v["sentence"].startswith("Blocked:") and "no Service selects it" in v["sentence"]


def test_the_receipt_names_the_agent_and_submission():
    ref, ex, s = live_referee("real_fix")
    run(ref.approve(s["submission_id"], by="alice"))
    receipt = ref.workspace.issue_receipt(s["contract_id"])
    assert receipt["fix"]["agent"] == "agent:bits" and receipt["fix"]["submission_id"] == s["submission_id"]


def _callback_referee(handler, monkeypatch):
    import httpx

    monkeypatch.setenv("SNIFFDOG_REFEREE_ALLOW_PRIVATE_CALLBACKS", "true")
    from .test_causal_canary import rig

    h, ex, mem, _ = rig("real_fix")
    ws = Workspace(mem)
    agent, _ = ws.create_agent("bits")
    sleeps = []

    async def no_sleep(seconds):
        sleeps.append(seconds)

    ref = Referee(h, workspace=ws, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), sleep=no_sleep)
    s = run(ref.submit(sub(claim=Claim(metric="memory_usage", direction="down"),
                           callback_url="http://agent.local/hook"), agent))
    return ref, ws, s, sleeps


def test_callbacks_are_signed_and_retried(monkeypatch):
    import hashlib
    import hmac

    import httpx

    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(500 if len(seen) < 3 else 200)

    ref, ws, s, sleeps = _callback_referee(handler, monkeypatch)

    async def go():
        await ref.approve(s["submission_id"], by="alice")
        await ref.drain()

    run(go())
    assert len(seen) == 3 and sleeps == [2, 8]
    body, sig = seen[-1].content, seen[-1].headers["X-Sniffdog-Signature"]
    assert sig == "sha256=" + hmac.new(ws.agent_secret("agent:bits").encode(), body, hashlib.sha256).hexdigest()
    assert b'"words": "proven"' in body or b'"words":"proven"' in body
    assert ref.store.get(s["submission_id"])["callback_status"] == "delivered"


def test_a_dead_callback_never_breaks_the_verdict(monkeypatch):
    import httpx

    ref, ws, s, sleeps = _callback_referee(lambda request: httpx.Response(503), monkeypatch)

    async def go():
        r = await ref.approve(s["submission_id"], by="alice")
        await ref.drain()
        return r

    assert run(go())["outcome"] == "confirmed"
    assert ref.store.get(s["submission_id"])["callback_status"].startswith("failed after 3 attempts")


def test_private_or_plain_http_callbacks_are_refused(monkeypatch):
    from backend.harness.referee import validate_callback_url

    monkeypatch.delenv("SNIFFDOG_REFEREE_ALLOW_PRIVATE_CALLBACKS", raising=False)
    for url in ("http://example.com/hook", "https://10.0.0.5/hook", "https://127.0.0.1/hook", "https://localhost/x"):
        with pytest.raises(Refused):
            validate_callback_url(url)
    monkeypatch.setenv("SNIFFDOG_REFEREE_ALLOW_PRIVATE_CALLBACKS", "true")
    validate_callback_url("http://10.0.0.5/hook")


def test_the_scorecard_grades_each_agent_on_its_trials():
    from backend.harness.memory import wilson_lower_bound

    ref, agent = referee()
    ids = []
    for dep in ("a", "b", "c", "d", "e"):
        ids.append(run(ref.submit(sub(workload={"namespace": "shop", "deployment": dep}), agent))["submission_id"])
    for sid, status in zip(ids, ("confirmed", "confirmed", "confirmed", "refuted", "blocked")):
        ref.store.update(sid, status=status)
    card = ref.scorecard()["agent:bits"]
    assert (card["trials"], card["proven"], card["not_proven"], card["blocked"]) == (4, 3, 1, 1)
    assert card["causal_trials"] == 4 and card["before_after_trials"] == 0
    assert card["wilson_lower_bound"] == round(wilson_lower_bound(3, 4), 4)
    assert len(card["last"]) == 5


def test_no_telemetry_at_all_points_at_prometheus():
    ref, agent = referee(Metrics(()))
    with pytest.raises(Refused, match="SNIFFDOG_PROMETHEUS_URL"):
        run(ref.submit(sub(), agent))


def test_a_claim_on_a_metric_with_no_data_is_blocked_at_submission():
    ref, agent = referee(Metrics(("p99_latency", "restart_count")))
    r = run(ref.submit(sub(claim=Claim(metric="error_rate", direction="down")), agent))
    assert r["status"] == "blocked" and "no error rate data" in r["reason"]
    assert ref.store.active_for("shop", "checkout") is None  # nothing to approve, nothing locked


def test_a_blocked_verdict_reads_cleanly_and_completely():
    ref, ex, s = live_referee("real_fix")
    ex.unsafe_to_clone[("shop", "checkout")] = ["no Service selects it"]
    v = run(ref.approve(s["submission_id"], by="alice"))["verdict"]
    assert v["sentence"].startswith("Blocked: can't test this safely on a copy: ")
    assert "verification:" not in v["sentence"] and v["sentence"].endswith("Production was not touched.")
    assert v["evidence"] is None  # nothing was measured
