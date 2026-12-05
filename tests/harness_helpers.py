"""Shared fixtures for harness tests: fake clock, scripted telemetry, a 'real' fake executor."""

from __future__ import annotations

from backend.harness import (
    Action,
    ActionKind,
    Comparator,
    Expectation,
    FixContract,
    SimulatedExecutor,
)
from backend.harness.contract import AbortCondition

ENTITY = "svc:checkout"

RUNBOOKS = [
    {
        "id": "rb-oom",
        "name": "OOM Recovery",
        "description": "Restart and raise memory",
        "failure_types": ["oom"],
        "entity_types": ["service"],
        "is_enabled": True,
        "actions": [
            {"type": "scale_up", "label": "Increase memory limit",
             "params": {"resource": "memory", "increment_pct": 25}, "order": 1},
            {"type": "restart_service", "label": "Restart", "params": {}, "order": 2},
        ],
    }
]


def prediction(pid="p1", entity_name="checkout-api", failure="oom", prev=50.0, cur=90.0, entity_id=ENTITY):
    return {
        "id": pid,
        "entity_id": entity_id,
        "entity_name": entity_name,
        "entity_type": "service",
        "failure_type": failure,
        "failure_label": "Out of memory",
        "severity": "critical",
        "confidence": 0.9,
        "time_to_failure": 300,
        "explanation": "memory climbing",
        "root_cause_attribution": [
            {"metric": "Memory Usage", "metric_key": "memory_usage", "previousValue": prev,
             "currentValue": cur, "unit": "%", "changeRate": 80.0}
        ],
        "ml_insights": {"causal_chains": []},
    }


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    async def sleep(self, dt: float) -> None:
        self.t += dt


class ScriptedMetrics:
    """metric values as a function of time; `applied_at` is set when the executor applies a change."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.script: dict[tuple[str, str], object] = {}
        self.applied_at: float | None = None

    def set(self, entity: str, metric: str, fn) -> None:
        self.script[(entity, metric)] = fn

    def list_metrics(self, entity: str) -> list[str]:
        return sorted(m for (e, m) in self.script if e == entity)

    async def read(self, entity: str, metric: str):
        fn = self.script.get((entity, metric))
        return fn(self) if fn else None

    def since_apply(self) -> float | None:
        return None if self.applied_at is None else self.clock.t - self.applied_at


class RealishExecutor(SimulatedExecutor):
    """Behaves like SimulatedExecutor but claims to be real, so outcomes count as canary evidence."""

    name = "fake-k8s"
    simulated = False


def contract(
    *,
    incident="p1",
    failure="oom",
    cid=None,
    source="runbook",
    target="checkout-api",
    risk="low",
    within=120,
    sustain=20,
    abort=True,
    extra_actions=None,
) -> FixContract:
    c = FixContract(
        incident_id=incident,
        entity_id=ENTITY,
        failure_type=failure,
        hypothesis="memory pressure is causing OOM; raising the limit relieves it",
        source=source,
        actions=[
            Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target=target, params={"increase_pct": 25}),
            *(extra_actions or []),
        ],
        expectations=[
            Expectation(metric="memory_usage", comparator=Comparator.DROP_PCT, value=15,
                        within_seconds=within, sustain_seconds=sustain)
        ],
        abort_if=[AbortCondition(metric="memory_usage", comparator=Comparator.RISE_PCT, value=25, grace_seconds=10)]
        if abort else [],
        risk=risk,
    )
    if cid:
        c.id = cid
    return c
