"""Contracts, signatures, memory, policy."""

import pytest
from pydantic import ValidationError

from backend.harness import (
    Action,
    ActionKind,
    AutonomyPolicy,
    Evidence,
    FixMemory,
    IncidentSignature,
    Outcome,
    Policy,
    model_output_schema,
    similarity,
)
from backend.harness.contract import Comparator, holds
from backend.harness.memory import wilson_lower_bound
from backend.harness.signature import normalize_entity_name

from .harness_helpers import contract, prediction


# ── contracts ────────────────────────────────────────────────────────────────

def test_scale_requires_exactly_one_of_delta_or_replicas():
    with pytest.raises(ValidationError):
        Action(kind=ActionKind.SCALE_DEPLOYMENT, target="a", params={})
    with pytest.raises(ValidationError):
        Action(kind=ActionKind.SCALE_DEPLOYMENT, target="a", params={"delta": 1, "replicas": 3})
    assert Action(kind=ActionKind.SCALE_DEPLOYMENT, target="a", params={"delta": 2})


def test_memory_patch_pct_bounds():
    for bad in (0, -5, 101):
        with pytest.raises(ValidationError):
            Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="a", params={"increase_pct": bad})


def test_contract_needs_an_expectation():
    c = contract()
    data = c.model_dump()
    data["expectations"] = []
    with pytest.raises(ValidationError):
        type(c).model_validate(data)


def test_model_schema_exposes_proposals():
    schema = model_output_schema()
    assert "proposals" in schema["properties"]
    assert "$defs" in schema


def test_relative_comparators_use_baseline():
    assert holds(Comparator.DROP_PCT, 15, observed=50, baseline=90)
    assert not holds(Comparator.DROP_PCT, 15, observed=85, baseline=90)
    assert holds(Comparator.RISE_PCT, 25, observed=120, baseline=90)
    assert not holds(Comparator.DROP_PCT, 15, observed=10, baseline=None)


# ── signatures ───────────────────────────────────────────────────────────────

def test_pod_suffix_is_stripped_but_real_words_survive():
    assert normalize_entity_name("checkout-api-7d9f8b6c4-xkp2r") == "checkout-api"
    assert normalize_entity_name("db-0") == "db"
    assert normalize_entity_name("payments-gateway-stage") == "payments-gateway-stage"


def test_different_failure_types_are_never_similar():
    a = IncidentSignature.from_prediction(prediction(failure="oom"))
    b = IncidentSignature.from_prediction(prediction(failure="crash"))
    assert similarity(a, b) == 0.0


def test_same_workload_scores_higher_than_other_workload():
    base = IncidentSignature.from_prediction(prediction())
    same = IncidentSignature.from_prediction(prediction(pid="p2"))
    other = IncidentSignature.from_prediction(prediction(pid="p3", entity_name="search-api"))
    assert similarity(base, same) == 1.0
    assert similarity(base, other) < similarity(base, same)


def test_direction_is_derived_from_values_not_abs_change_rate():
    sig = IncidentSignature.from_prediction(prediction(prev=90, cur=40))
    assert "memory_usage:down" in sig.metrics


# ── memory ───────────────────────────────────────────────────────────────────

class WallClock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _run(mem: FixMemory, pid: str, outcome: Outcome, evidence=Evidence.CANARY, *, wall: WallClock | None = None,
         cid=None, entity="checkout-api", **kw):
    mem.record_incident(prediction(pid=pid, entity_name=entity))
    c = contract(incident=pid, cid=cid or f"fc_{pid}", **kw)
    mem.add_proposed(c)
    if wall:
        wall.t += 60
    mem.record_outcome(c.id, outcome, evidence, {})
    return c


def test_wilson_bound_penalises_small_samples():
    assert wilson_lower_bound(1, 1) < wilson_lower_bound(9, 9) < 1.0
    assert wilson_lower_bound(0, 0) == 0.0


def test_recall_ranks_fix_classes_by_evidence():
    mem = FixMemory()
    for i in range(4):
        _run(mem, f"a{i}", Outcome.CONFIRMED)
    _run(mem, "b0", Outcome.REFUTED, failure="oom", extra_actions=[
        Action(kind=ActionKind.RESTART_DEPLOYMENT, target="checkout-api")])
    sig = IncidentSignature.from_prediction(prediction(pid="new"))
    recalled = mem.recall(sig, exclude_incident="new")
    assert recalled[0].fix_class == "oom:patch_memory_limit"
    assert recalled[0].confirmed == 4 and recalled[0].exemplar is not None
    assert recalled[0].score > recalled[-1].score


def test_simulated_runs_do_not_count_as_evidence_by_default():
    mem = FixMemory()
    for i in range(3):
        _run(mem, f"s{i}", Outcome.CONFIRMED, Evidence.SIMULATED)
    sig = IncidentSignature.from_prediction(prediction(pid="new"))
    assert mem.recall(sig) == []
    assert mem.class_stats("oom:patch_memory_limit").trials == 0
    assert mem.overview()["simulated_attempts"] == 3


def test_simulated_runs_count_when_explicitly_enabled():
    mem = FixMemory(count_simulated=True)
    _run(mem, "s0", Outcome.CONFIRMED, Evidence.SIMULATED)
    assert mem.class_stats("oom:patch_memory_limit").trials == 1


def test_repeated_refutation_suppresses_a_fix_class():
    mem = FixMemory()
    _run(mem, "r0", Outcome.REFUTED)
    _run(mem, "r1", Outcome.ABORTED)
    sig = IncidentSignature.from_prediction(prediction(pid="new"))
    (fix,) = mem.recall(sig)
    assert fix.suppressed and fix.confirmed == 0 and fix.exemplar is None


def test_recurrence_downgrades_a_confirmed_fix():
    wall = WallClock()
    mem = FixMemory(clock=wall)
    _run(mem, "p1", Outcome.CONFIRMED, wall=wall, cid="fc_hold")
    wall.t += 3600  # same workload, same signature, an hour later
    _, recurred = mem.record_incident(prediction(pid="p2"))
    assert recurred == ["fc_hold"]
    stats = mem.class_stats("oom:patch_memory_limit")
    assert stats.successes == 0 and stats.recurred == 1


def test_echo_within_min_gap_is_not_recurrence():
    wall = WallClock()
    mem = FixMemory(clock=wall)
    _run(mem, "p1", Outcome.CONFIRMED, wall=wall)
    wall.t += 30
    _, recurred = mem.record_incident(prediction(pid="p2"))
    assert recurred == []


def test_recurrence_requires_same_workload():
    wall = WallClock()
    mem = FixMemory(clock=wall)
    _run(mem, "p1", Outcome.CONFIRMED, wall=wall)
    wall.t += 3600
    _, recurred = mem.record_incident(prediction(pid="p2", entity_name="search-api"))
    assert recurred == []


def test_backtest_lists_prior_attempts_of_the_fix_class():
    mem = FixMemory()
    _run(mem, "a", Outcome.CONFIRMED)
    _run(mem, "b", Outcome.REFUTED)
    sig = IncidentSignature.from_prediction(prediction(pid="new"))
    bt = mem.backtest(sig, "oom:patch_memory_limit")
    assert bt["matches"] == 2 and bt["held"] == 1


def test_model_calibration_needs_enough_trials():
    mem = FixMemory()
    for i in range(4):
        _run(mem, f"m{i}", Outcome.CONFIRMED, source="model")
    assert mem.source_calibration("model") is None
    _run(mem, "m4", Outcome.CONFIRMED, source="model")
    assert mem.source_calibration("model") > 0.5


def test_memory_persists_across_connections(tmp_path):
    db = tmp_path / "mem.sqlite3"
    m1 = FixMemory(db)
    _run(m1, "a", Outcome.CONFIRMED)
    m1.close()
    m2 = FixMemory(db)
    assert m2.class_stats("oom:patch_memory_limit").successes == 1


# ── policy ───────────────────────────────────────────────────────────────────

def test_policy_fences_blast_radius():
    p = Policy()
    ok = contract()
    assert p.violations(ok, allowed_targets={"checkout-api"}) == []
    assert p.violations(ok, allowed_targets={"other"})  # target outside blast radius

    prot = contract(extra_actions=[
        Action(kind=ActionKind.RESTART_DEPLOYMENT, target="checkout-api", namespace="kube-system")])
    assert any("protected" in v for v in p.violations(prot))

    down = contract(extra_actions=[
        Action(kind=ActionKind.SCALE_DEPLOYMENT, target="checkout-api", params={"delta": -1})])
    assert any("scaling down" in v for v in p.violations(down))

    big = contract(extra_actions=[
        Action(kind=ActionKind.SCALE_DEPLOYMENT, target="checkout-api", params={"delta": 10})])
    assert any("exceeds" in v for v in p.violations(big))


def test_autonomy_is_earned_and_capped_by_config():
    from backend.harness.memory import ClassStats

    strong = ClassStats("oom:patch_memory_limit", trials=12, successes=12, recurred=0, lower_bound=0.9)
    weak = ClassStats("oom:patch_memory_limit", trials=2, successes=2, recurred=0, lower_bound=0.5)
    c = contract(risk="low")

    assert not AutonomyPolicy().decide(c, strong).earned  # default max level: suggest
    auto = AutonomyPolicy(max_level="canary_auto")
    assert auto.decide(c, strong).earned
    assert not auto.decide(c, weak).earned
    assert not auto.decide(contract(risk="high"), strong).earned
    flappy = ClassStats("x", trials=12, successes=8, recurred=4, lower_bound=0.85)
    assert not auto.decide(c, flappy).earned
