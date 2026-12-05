"""Causal verification of a fix: a controlled canary, judged sequentially.

A before/after check cannot tell "the fix worked" from "traffic dropped at 3am", an upstream
recovering, or a cache warming up. A causal canary runs the change on a *treatment* arm and
compares it with a *control* arm that serves the same traffic at the same time, so anything
that moves both arms cancels out of the comparison.

Designs (``choose_design``):

``two_arm``        Pod-template changes (e.g. a memory limit). Two fresh clone Deployments behind
                   the same Service labels: treatment (changed) and baseline (unchanged). Both are
                   fresh, so "pods were just restarted" cannot pass for "the change worked" (the
                   fresh-baseline practice from Kayenta's canary analysis).
``fresh_vs_aged``  Restarts. A fresh clone of the unchanged template vs the untouched existing pods:
                   "fresh vs aged" is exactly the restart hypothesis.
(none)             Capacity changes alter every pod's load, so they cannot be split between pods;
                   they keep the before/after check and are recorded as weaker evidence.

Test: per poll, the paired difference ``treatment - control`` is accumulated into batch means
(blunting the autocorrelation of rate()-smoothed series), and a normal-mixture confidence
sequence (Robbins 1970; Howard et al. 2021) bounds the mean difference. A confidence sequence is
valid at every look simultaneously, so the harness may judge after each poll and stop early
without inflating false confirmations, the "peeking" problem of fixed-sample canary checks. The
noise scale is a plug-in estimate with a floor, as in production sequential A/B testing.

Everything here is pure and works on JSON-able dicts, so a verdict in progress lives in the
fix graph's checkpointed state and survives a restart.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import asdict, dataclass

from .contract import AUTOMATABLE_KINDS, ActionKind, Comparator, FixContract, holds

TWO_ARM = "two_arm"
FRESH_VS_AGED = "fresh_vs_aged"

CONTINUE, CONFIRMED, REFUTED, HARM = "continue", "confirmed", "refuted", "harm"


@dataclass(frozen=True)
class CausalConfig:
    alpha: float = 0.05  # error rate of the confidence sequence, over the whole observation
    replicas: int = 1  # pods per arm
    batch_seconds: float = 60.0  # polls are grouped into batches at least this long
    warmup_seconds: float = 30.0  # ignore start-up transients of fresh pods
    ready_timeout_seconds: float = 300.0
    min_batches: int = 3
    harm_margin: float = 0.10  # treatment confidently >10% worse than control: abort
    min_effect: float = 0.02  # smallest relative benefit worth confirming when none is predicted
    noise_floor: float = 0.005  # relative noise floor: constant series must not look infinitely precise
    target_batches: int = 10  # the mixture boundary is tightest around this many batches

    def batch_size(self, poll_interval: float) -> int:
        return max(1, math.ceil(self.batch_seconds / max(poll_interval, 1e-9)))


def choose_design(contract: FixContract) -> str | None:
    """Which controlled design can test this contract, or None when it is not splittable."""
    automatable = [a for a in contract.actions if a.kind in AUTOMATABLE_KINDS]
    kinds = {a.kind for a in automatable}
    if not kinds or ActionKind.SCALE_DEPLOYMENT in kinds:
        return None
    if len({(a.namespace, a.target) for a in automatable}) != 1:
        return None
    return FRESH_VS_AGED if kinds == {ActionKind.RESTART_DEPLOYMENT} else TWO_ARM


CLONE_SAFE_KEY = "sniffdog.io/clone-safe"  # operators can vouch for ("true") or forbid ("false") cloning

# A clone is only harmless for a stateless workload that answers requests. These rules are a heuristic: they
# catch the common shapes of a workload that does work on its own, and a workload with side effects that looks
# like a web service still passes. SNIFFDOG_CLONE=annotated turns the heuristic off: nothing is cloned unless
# its owner has annotated it clone-safe.
WORKER_WORDS = frozenset({"worker", "workers", "consumer", "consumers", "cron", "cronjob", "scheduler", "sidekiq",
                          "celery", "beat", "queue", "queues", "job", "jobs", "batch", "resque", "rq", "dramatiq",
                          "subscriber", "poller", "daemon", "migrator", "migrate", "migrations"})
WORKER_COMMANDS = frozenset({"worker", "consumer", "sidekiq", "celery", "resque", "dramatiq", "scheduler", "beat"})
SIDE_PORTS = frozenset({"metrics", "metric", "prometheus", "prom", "monitoring", "telemetry", "health", "healthz",
                        "probe", "probes", "admin", "debug", "pprof", "status"})
_WORD = re.compile(r"[A-Za-z]+")


def clone_policy() -> str:
    """``auto`` (the heuristic decides) or ``annotated`` (only workloads annotated clone-safe=true are cloned)."""
    value = os.getenv("SNIFFDOG_CLONE", "auto").strip().lower()
    return "annotated" if value in ("annotated", "annotation", "opt-in", "optin", "strict") else "auto"


def _words(*texts) -> set[str]:
    return {w.lower() for t in texts if isinstance(t, str) for w in _WORD.findall(t)}


def _routes_requests(svc: dict) -> bool:
    """Does this Service send the workload requests, rather than only expose it for scraping or discovery?"""
    spec = svc.get("spec") or {}
    if str(spec.get("clusterIP") or "").lower() == "none":
        return False  # headless: discovery, not load balancing; arms would not share traffic evenly
    ports = spec.get("ports") or []
    return not ports or not all(str(p.get("name") or "").lower() in SIDE_PORTS for p in ports)


def clone_blockers(deployment: dict, services: list[dict]) -> list[str]:
    """Reasons a Deployment must NOT be cloned for a canary (empty list = safe to clone).

    A clone runs the real workload: for a queue consumer or job runner it would do real work too
    (double-processed messages, duplicate emails), and it would receive no comparable traffic.
    Inputs are API-shaped dicts (camelCase), so the rules are testable without a cluster.
    """
    meta = deployment.get("metadata") or {}
    flag = str((meta.get("annotations") or {}).get(CLONE_SAFE_KEY, "")).strip().lower()
    if flag in ("false", "no", "0"):
        return [f"annotated {CLONE_SAFE_KEY}=false"]
    spec = deployment.get("spec") or {}
    template = spec.get("template") or {}
    pod = template.get("spec") or {}
    labels = (template.get("metadata") or {}).get("labels") or {}

    problems: list[str] = []
    if (spec.get("replicas") or 0) < 1:
        problems.append("it has no running replicas")
    if pod.get("hostNetwork"):
        problems.append("it uses hostNetwork, so a clone would collide on the node's ports")
    for c in pod.get("containers") or []:
        if any(port.get("hostPort") for port in c.get("ports") or []):
            problems.append(f"container {c.get('name')} binds a hostPort")
    for v in pod.get("volumes") or []:
        claim = (v.get("persistentVolumeClaim") or {}).get("claimName")
        if claim:
            problems.append(f"it mounts the PersistentVolumeClaim {claim}, which a clone would share or contend for")
    if flag in ("true", "yes", "1"):
        return problems  # the operator vouches that it is a stateless, traffic-serving workload
    if clone_policy() == "annotated":
        return problems + [f"SNIFFDOG_CLONE=annotated and it is not annotated {CLONE_SAFE_KEY}=true"]

    selecting = [
        svc for svc in services
        if (sel := (svc.get("spec") or {}).get("selector")) and all(labels.get(k) == v for k, v in sel.items())
    ]
    if not any(_routes_requests(svc) for svc in selecting):
        why = ("only a headless or metrics/health Service selects it" if selecting
               else "no Service routes traffic to it")
        problems.append(
            f"{why}, so it is probably a worker or consumer: a clone would do real work "
            f"(double-processing) and see no comparable traffic. Annotate {CLONE_SAFE_KEY}=true if it is safe")
    containers = pod.get("containers") or []
    hints = _words(meta.get("name"), labels.get("app.kubernetes.io/component"), labels.get("component"),
                   labels.get("role"), labels.get("tier"), *(c.get("name") for c in containers))
    # a command line is looser text (`--batch-size`, `--queue-depth`), so only the unmistakable words count there
    ran = _words(*(part for c in containers for part in (c.get("command") or []) + (c.get("args") or [])))
    looks = sorted((hints & WORKER_WORDS) | (ran & WORKER_COMMANDS))
    if looks:
        problems.append(
            f"its name, labels or command say '{looks[0]}', so it may do work on its own rather than answer "
            f"requests: a clone would do that work twice. Annotate {CLONE_SAFE_KEY}=true if it is safe")
    return problems


def arm_names(contract: FixContract) -> dict[str, str]:
    """Deterministic clone names, so a crashed run can always find and remove its arms.

    Pods of ``<dep>-sdt<id>`` are named ``<dep>-sdt<id>-<hash>-<suffix>``: three segments after
    ``<dep>-``, so the two-segment pod pattern that selects the original Deployment never matches them.
    """
    dep = next(a.target for a in contract.actions if a.kind in AUTOMATABLE_KINDS)
    short = contract.id.removeprefix("fc_")[:6]
    stem = dep[: 63 - len(short) - 4]
    return {"treatment": f"{stem}-sdt{short}", "baseline": f"{stem}-sdb{short}"}


# ── the sequential test ──────────────────────────────────────────────────────

def benefit_sign(comparator: Comparator) -> int:
    """+1 when the prediction says the metric should go up, -1 when it should go down."""
    return 1 if comparator in (Comparator.RISE_PCT, Comparator.GT, Comparator.GE) else -1


def predicted_effect(comparator: Comparator, value: float) -> float:
    """Relative benefit the contract predicts (0 when it predicts a level, not a change)."""
    return abs(value) / 100.0 if comparator.is_relative else 0.0


def confidence_radius(n: int, sigma: float, alpha: float, rho: float) -> float:
    """Half-width of a normal-mixture confidence sequence for the mean of n observations.

    P(exists n: |mean_n - mu| > radius_n) <= alpha, for sigma-sub-Gaussian observations.
    """
    v = n * sigma * sigma
    return math.sqrt(2.0 * (v + rho) * math.log(math.sqrt((v + rho) / rho) / alpha)) / n


def new_series() -> dict:
    # streaming sums of the paired differences d_t, enough for the mean, variance and lag-1 autocorrelation
    return {"n_obs": 0, "s": 0.0, "ss": 0.0, "lag": 0.0, "first": None, "last": None,
            "t_sum": 0.0, "c_sum": 0.0, "pending": 0, "batches": 0}


def add_pair(series: dict, treatment: float, control: float, batch_size: int) -> None:
    d = treatment - control
    if series["last"] is not None:
        series["lag"] += d * series["last"]
    else:
        series["first"] = d
    series["last"] = d
    series["s"] += d
    series["ss"] += d * d
    series["t_sum"] += treatment
    series["c_sum"] += control
    series["n_obs"] += 1
    series["pending"] += 1
    if series["pending"] >= batch_size:  # a batch is a "look": the cadence at which a verdict may be taken
        series["batches"] += 1
        series["pending"] = 0


def long_run_sd(series: dict) -> tuple[float, float]:
    """(sd of the differences inflated for autocorrelation, the autocorrelation used).

    Polled metrics are smoothed (rate windows, gauges that drift), so consecutive differences are
    correlated and their mean is noisier than an i.i.d. formula says. Under an AR(1) approximation
    the long-run variance is gamma0 * (1 + phi) / (1 - phi). phi is estimated from the data with a
    +2/sqrt(n) margin, so an early, noisy estimate errs towards caution.
    """
    n, s = series["n_obs"], series["s"]
    m = s / n
    gamma0 = max(series["ss"] / n - m * m, 0.0)
    if n < 3 or gamma0 == 0.0:
        return math.sqrt(gamma0), 0.0
    cross = series["lag"] - m * ((s - series["first"]) + (s - series["last"])) + (n - 1) * m * m
    phi_hat = cross / (n * gamma0)
    phi = min(0.97, max(0.0, phi_hat + 2.0 / math.sqrt(n)))
    return math.sqrt(gamma0 * (1 + phi) / (1 - phi)), phi


@dataclass
class Judgement:
    decision: str
    batches: int
    effect: float | None = None  # relative benefit, point estimate (+ = better, in the predicted direction)
    lower: float | None = None
    upper: float | None = None
    treatment_level: float | None = None
    control_level: float | None = None
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def judge(series: dict, comparator: Comparator, value: float, cfg: CausalConfig) -> Judgement:
    """Decide whether the treatment arm causally beats control by the predicted amount."""
    n_obs, n = series["n_obs"], series["batches"]
    if n_obs == 0:
        return Judgement(CONTINUE, 0, reason="no paired samples yet")
    t_level = series["t_sum"] / n_obs
    c_level = series["c_sum"] / n_obs
    if n < 2:
        return Judgement(CONTINUE, n, treatment_level=t_level, control_level=c_level,
                         reason="collecting batches")
    scale = max(abs(c_level), 1e-9)
    mean_d = series["s"] / n_obs
    sd, _ = long_run_sd(series)
    sigma = max(sd, cfg.noise_floor * scale, 1e-12)
    per_batch = max(1, round(n_obs / n))  # the mixture is tuned to be tightest near target_batches looks
    radius = confidence_radius(n_obs, sigma, cfg.alpha, sigma * sigma * cfg.target_batches * per_batch)
    sign = benefit_sign(comparator)
    effect = sign * mean_d / scale
    lower, upper = (sign * mean_d - radius) / scale, (sign * mean_d + radius) / scale
    j = Judgement(CONTINUE, n, round(effect, 4), round(lower, 4), round(upper, 4), t_level, c_level)

    if upper < -cfg.harm_margin:
        j.decision, j.reason = HARM, f"treatment is worse than control by more than {cfg.harm_margin:.0%}"
        return j
    if n < cfg.min_batches:
        j.reason = f"{n}/{cfg.min_batches} batches"
        return j
    needed = max(predicted_effect(comparator, value), cfg.min_effect)
    level_ok = comparator.is_relative or holds(comparator, value, t_level, None)
    if lower > 0 and effect >= needed and level_ok:
        j.decision, j.reason = CONFIRMED, "treatment beats control by the predicted amount"
    elif upper < needed:
        j.decision, j.reason = REFUTED, f"the predicted benefit of {needed:.0%} is ruled out"
    else:
        j.reason = "not yet decisive"
    return j


def treatment_aborts(contract: FixContract, treatment: dict, control: dict) -> str | None:
    """An abort_if condition evaluated on the treatment arm, relative to control at the same moment."""
    for ab in contract.abort_if:
        t, c = treatment.get(ab.metric), control.get(ab.metric)
        if t is not None and holds(ab.comparator, ab.value, t, c):
            return f"{ab.metric}={t:g} on the treatment arm ({ab.comparator.value} {ab.value:g} vs control {c})"
    return None


# Metrics an action moves by construction: raising a memory limit lowers "memory % of limit" whether or
# not the incident is fixed. A benefit on these is reported with a caveat, never as clean proof.
MECHANICAL: dict[ActionKind, frozenset[str]] = {
    ActionKind.PATCH_MEMORY_LIMIT: frozenset({"memory_usage"}),
}


def mechanical_metrics(contract: FixContract) -> list[str]:
    moved = set().union(*(MECHANICAL.get(a.kind, frozenset()) for a in contract.actions))
    for a in contract.actions:  # another agent's change that sets a memory limit moves the same metric
        patch = getattr(a, "container_patch", None)
        if patch is not None and (patch.resources.get("limits") or {}).get("memory"):
            moved.add("memory_usage")
    return [e.metric for e in contract.expectations if e.metric in moved]


def describe(metric: str, j: Judgement, cfg: CausalConfig) -> str:
    if j.effect is None:
        return f"{metric}: {j.reason}"
    level = (f", treatment {j.treatment_level:.3g} vs control {j.control_level:.3g}"
             if j.treatment_level is not None else "")
    return (f"{metric}: benefit {j.effect:+.1%} vs control ({1 - cfg.alpha:.0%} CS {j.lower:+.1%}..{j.upper:+.1%}, "
            f"{j.batches} batches{level})")
