"""The causal canary's statistics: error rates measured by simulation, not assumed."""

import random

from backend.harness.causal import (
    CONFIRMED,
    CONTINUE,
    FRESH_VS_AGED,
    HARM,
    REFUTED,
    TWO_ARM,
    CausalConfig,
    add_pair,
    arm_names,
    choose_design,
    confidence_radius,
    judge,
    new_series,
)
from backend.harness.contract import Action, ActionKind, Comparator, Expectation, FixContract

CFG = CausalConfig()


def _run(treat_mean, ctrl_mean=100.0, *, comparator=Comparator.DROP_PCT, value=15.0, noise=5.0, batches=40,
         batch_size=4, ar=0.0, seed=0, cfg=CFG):
    """Judge after every batch (peeking at each look) and return the first decision."""
    rng = random.Random(seed)
    series = new_series()
    et = ec = 0.0
    for _ in range(batches * batch_size):
        et = ar * et + rng.gauss(0, noise)  # AR(1) when ar > 0
        ec = ar * ec + rng.gauss(0, noise)
        shared = rng.gauss(0, 10)  # load swings hit both arms: the reason for a control arm
        add_pair(series, treat_mean + shared + et, ctrl_mean + shared + ec, batch_size)
        if series["pending"] == 0:
            j = judge(series, comparator, value, cfg)
            if j.decision != CONTINUE:
                return j
    return judge(series, comparator, value, cfg)


def test_no_effect_is_almost_never_confirmed_even_when_peeking_every_batch():
    trials = 400
    false = sum(_run(100.0, seed=s, value=0.0).decision == CONFIRMED for s in range(trials))
    assert false / trials <= CFG.alpha, false


def test_autocorrelated_noise_stays_within_the_error_budget():
    """Polled, rate()-smoothed metrics are autocorrelated; an i.i.d. test would be overconfident (13-23%
    false confirmations at phi 0.6-0.8 before the long-run variance correction)."""
    for ar, batch in ((0.6, 4), (0.8, 4), (0.9, 12)):
        trials = 300
        false = sum(_run(100.0, seed=s, value=0.0, ar=ar, batch_size=batch).decision == CONFIRMED
                    for s in range(trials))
        assert false / trials <= CFG.alpha, (ar, false)


def test_a_real_effect_is_confirmed():
    hits = [_run(78.0, seed=s) for s in range(50)]  # 22% better than control, 15% predicted
    assert sum(j.decision == CONFIRMED for j in hits) >= 45
    assert all(0.10 < j.effect < 0.35 for j in hits if j.decision == CONFIRMED)


def test_a_smaller_effect_than_predicted_is_refuted_not_confirmed():
    out = [_run(96.0, seed=s, batches=120).decision for s in range(30)]  # 4% real, 15% predicted
    assert CONFIRMED not in out
    assert out.count(REFUTED) >= 25


def test_a_fix_that_hurts_is_flagged_as_harm():
    assert _run(140.0, seed=1).decision == HARM


def test_shared_load_swings_cancel_out():
    """A huge swing that hits both arms (traffic drop) must not look like an effect."""
    series = new_series()
    for i in range(40):
        load = 100.0 if i < 20 else 40.0  # traffic collapses mid-observation
        add_pair(series, load + (i % 3), load + ((i + 1) % 3), 4)
    assert judge(series, Comparator.DROP_PCT, 15.0, CFG).decision != CONFIRMED


def test_absolute_predictions_also_need_the_level():
    # treatment clearly better than control but still above the predicted ceiling of 50
    j = _run(80.0, comparator=Comparator.LT, value=50.0, seed=3)
    assert j.decision != CONFIRMED


def test_confidence_radius_shrinks_and_is_wider_for_smaller_alpha():
    r = [confidence_radius(n, 1.0, 0.05, 10.0) for n in (2, 10, 100, 1000)]
    assert r == sorted(r, reverse=True)
    assert confidence_radius(10, 1.0, 0.01, 10.0) > confidence_radius(10, 1.0, 0.05, 10.0)


def _contract(*kinds, target="checkout-api"):
    acts = []
    for k in kinds:
        params = {"delta": 1} if k is ActionKind.SCALE_DEPLOYMENT else (
            {"increase_pct": 25} if k is ActionKind.PATCH_MEMORY_LIMIT else {})
        acts.append(Action(kind=k, target=target, namespace="shop", params=params))
    return FixContract(id="fc_abcdef123456", hypothesis="hyp", actions=acts,
                       expectations=[Expectation(metric="memory_usage", comparator="drop_pct", value=15,
                                                 within_seconds=300)])


def test_design_choice():
    assert choose_design(_contract(ActionKind.RESTART_DEPLOYMENT)) == FRESH_VS_AGED
    assert choose_design(_contract(ActionKind.PATCH_MEMORY_LIMIT)) == TWO_ARM
    assert choose_design(_contract(ActionKind.PATCH_MEMORY_LIMIT, ActionKind.RESTART_DEPLOYMENT)) == TWO_ARM
    assert choose_design(_contract(ActionKind.SCALE_DEPLOYMENT)) is None  # changes everyone's load
    assert choose_design(_contract(ActionKind.NOTIFY)) is None


def test_arm_names_never_match_the_original_pod_pattern():
    import re

    names = arm_names(_contract(ActionKind.PATCH_MEMORY_LIMIT, target="checkout-api"))
    assert names == {"treatment": "checkout-api-sdtabcdef", "baseline": "checkout-api-sdbabcdef"}
    original_pods = re.compile(r"^checkout-api-[a-z0-9]+-[a-z0-9]+$")  # what the PromQL templates select
    for arm in names.values():
        assert not original_pods.match(f"{arm}-7d9f8b6c5d-x2k4q")
    long = arm_names(_contract(ActionKind.RESTART_DEPLOYMENT, target="a" * 70))
    assert all(len(n) <= 63 for n in long.values())
