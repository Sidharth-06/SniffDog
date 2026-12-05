"""Sources of fix contracts: memory, runbooks, and the model."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Protocol

from .contract import (
    AbortCondition,
    Action,
    ActionKind,
    Comparator,
    Expectation,
    FixContract,
)
from .memory import FixMemory, RecalledFix
from .model import ModelClient, ModelRequest, runbook_action_kind
from .policy import AutonomyDecision
from .signature import IncidentSignature, normalize_entity_name, normalize_metric


_DNS1123 = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")


def deployment_name(prediction: dict) -> str:
    """Kubernetes workload name for the incident (DNS-1123).

    An explicit ``deployment`` (e.g. from Alertmanager labels) wins; otherwise it is derived
    from the entity name on a best-effort basis.
    """
    explicit = str(prediction.get("deployment") or "").strip().lower()
    if _DNS1123.match(explicit):
        return explicit
    name = normalize_entity_name(prediction.get("entity_name", ""))
    return re.sub(r"[^a-z0-9-]+", "-", name).strip("-") or "unknown"


def incident_namespace(prediction: dict, default: str) -> str:
    """The incident's own namespace when it carries a valid one, else the harness default."""
    ns = str(prediction.get("namespace") or "").strip().lower()
    return ns if _DNS1123.match(ns) else default


@dataclass
class ProposalContext:
    prediction: dict
    signature: IncidentSignature
    recalled: list[RecalledFix]
    incident_id: str
    entity_id: str
    namespace: str
    deployment: str
    observable_metrics: list[str] | None  # None = unknown
    memory: FixMemory
    runbooks: list[dict] = field(default_factory=list)  # runbook_view()s for this failure type
    recent_logs: list[str] = field(default_factory=list)  # sanitized


@dataclass
class Proposal:
    contract: FixContract
    score: float
    reasons: list[str] = field(default_factory=list)
    backtest: dict = field(default_factory=dict)
    autonomy: AutonomyDecision | None = None

    def to_dict(self) -> dict:
        return {
            "contract": self.contract.model_dump(mode="json"),
            "fix_class": self.contract.fix_class,
            "score": round(self.score, 4),
            "reasons": self.reasons,
            "backtest": self.backtest,
            "autonomy": self.autonomy.to_dict() if self.autonomy else None,
        }


class Proposer(Protocol):
    name: str

    async def propose(self, ctx: ProposalContext) -> list[Proposal]: ...


def _primary_metric(prediction: dict) -> tuple[str, str] | None:
    """(metric_key, 'up'|'down') of the main anomalous metric, or None."""
    for rc in prediction.get("root_cause_attribution") or []:
        key = normalize_metric(rc.get("metric_key") or rc.get("metric", ""))
        if not key:
            continue
        if rc.get("direction") in ("up", "down"):  # alerts know the direction, not a before/after pair
            return key, rc["direction"]
        try:
            delta = float(rc.get("currentValue", 0)) - float(rc.get("previousValue", 0))
        except (TypeError, ValueError):
            delta = 0.0
        return key, "down" if delta < 0 else "up"
    return None


class MemoryProposer:
    """Replays fixes that demonstrably held on similar incidents, retargeted to this workload."""

    name = "memory"

    async def propose(self, ctx: ProposalContext) -> list[Proposal]:
        out: list[Proposal] = []
        for r in ctx.recalled:
            if r.suppressed or r.exemplar is None:
                continue
            c = r.exemplar.model_copy(deep=True)
            c.id = "fc_" + uuid.uuid4().hex[:12]
            c.incident_id, c.entity_id = ctx.incident_id, ctx.entity_id
            c.source, c.source_ref = "memory", r.exemplar.id
            c.confidence = max(0.0, min(1.0, r.score))
            for a in c.actions:
                if a.kind not in (ActionKind.NOTIFY, ActionKind.MANUAL):
                    a.target, a.namespace = ctx.deployment, ctx.namespace
            for item in [*c.expectations, *c.abort_if]:
                item.entity_id = None
            reason = (
                f"held on {r.confirmed - r.recurred}/{r.attempts} similar incidents "
                f"(mean similarity {r.mean_similarity:.2f}, recurred {r.recurred})"
            )
            out.append(Proposal(c, score=r.score, reasons=[reason]))
        return out


class RunbookProposer:
    """Turns static runbooks into contracts by deriving expectations from the incident's own metric."""

    name = "runbook"

    def __init__(self, runbooks: list[dict], base_score: float = 0.3) -> None:
        self._runbooks = runbooks
        self._base = base_score

    async def propose(self, ctx: ProposalContext) -> list[Proposal]:
        primary = _primary_metric(ctx.prediction)
        if primary is None:
            return []
        metric, direction = primary
        entity_type = (ctx.prediction.get("entity_type") or "").lower()
        out: list[Proposal] = []
        for rb in self._runbooks:
            if not rb.get("is_enabled", True):
                continue
            if ctx.signature.failure_type not in rb.get("failure_types", []):
                continue
            if rb.get("entity_types") and entity_type not in rb["entity_types"]:
                continue
            actions = [self._map_action(a, ctx) for a in sorted(rb["actions"], key=lambda a: a.get("order", 0))]
            if direction == "up":
                expect = Expectation(metric=metric, comparator=Comparator.DROP_PCT, value=15,
                                     within_seconds=180, sustain_seconds=30)
                abort = AbortCondition(metric=metric, comparator=Comparator.RISE_PCT, value=25, grace_seconds=60)
            else:
                expect = Expectation(metric=metric, comparator=Comparator.RISE_PCT, value=15,
                                     within_seconds=180, sustain_seconds=30)
                abort = AbortCondition(metric=metric, comparator=Comparator.DROP_PCT, value=25, grace_seconds=60)
            c = FixContract(
                incident_id=ctx.incident_id,
                entity_id=ctx.entity_id,
                failure_type=ctx.signature.failure_type,
                hypothesis=(
                    f"{ctx.deployment}: {metric.replace('_', ' ')} moving {direction} is driving "
                    f"{ctx.signature.failure_type.replace('_', ' ')}; '{rb['name']}' should reverse it."
                ),
                rationale=rb.get("description", ""),
                source="runbook",
                source_ref=rb["id"],
                actions=actions,
                expectations=[expect],
                abort_if=[abort],
                risk="medium" if any(a.kind is ActionKind.RESTART_DEPLOYMENT for a in actions) else "low",
                confidence=self._base,
            )
            out.append(Proposal(c, score=self._base, reasons=[f"runbook '{rb['name']}' (unproven for this signature)"]))
        return out

    @staticmethod
    def _map_action(a: dict, ctx: ProposalContext) -> Action:
        p, label = a.get("params") or {}, a.get("label", "")
        ns, dep = ctx.namespace, ctx.deployment
        kind = ActionKind(runbook_action_kind(a))  # same rule that labels runbook_view's fix_class
        if kind is ActionKind.RESTART_DEPLOYMENT:
            return Action(kind=kind, target=dep, namespace=ns, description=label)
        if kind is ActionKind.SCALE_DEPLOYMENT:
            return Action(kind=kind, target=dep, namespace=ns,
                          params={"delta": int(p.get("increment", 1))}, description=label)
        if kind is ActionKind.PATCH_MEMORY_LIMIT:
            pct = min(float(p.get("increment_pct", 25)), 100.0)
            return Action(kind=kind, target=dep, namespace=ns, params={"increase_pct": pct}, description=label)
        if kind is ActionKind.NOTIFY:
            return Action(kind=kind, target=str(p.get("channel", "on-call")), description=label)
        return Action(kind=ActionKind.MANUAL, target=dep, namespace=ns, description=label or a.get("type", ""))


class ModelProposer:
    """Asks the fine-tuned model (bloodhound1) for contracts. Calibrated by its own track record."""

    name = "model"

    def __init__(self, client: ModelClient, max_proposals: int = 3, default_calibration: float = 0.5) -> None:
        self._client = client
        self._max = max_proposals
        self._default_calibration = default_calibration

    async def propose(self, ctx: ProposalContext) -> list[Proposal]:
        req = ModelRequest(
            prediction=ctx.prediction,
            namespace=ctx.namespace,
            deployment=ctx.deployment,
            observable_metrics=ctx.observable_metrics or [],
            memory=[r.to_dict() for r in ctx.recalled],
            max_proposals=self._max,
            runbooks=ctx.runbooks,
            recent_logs=ctx.recent_logs,
        )
        proposals = await self._client.propose(req)
        calibration = ctx.memory.source_calibration("model")
        calib = self._default_calibration if calibration is None else calibration
        basis = (
            "calibrated on its own past outcomes"
            if calibration is not None
            else f"uncalibrated (<5 trials), default {calib:.2f}"
        )
        out: list[Proposal] = []
        for mp in proposals:
            c = mp.to_contract(
                incident_id=ctx.incident_id,
                entity_id=ctx.entity_id,
                failure_type=ctx.signature.failure_type,
                source_ref=self._client.name,
            )
            out.append(Proposal(c, score=round(mp.confidence * calib, 4),
                                reasons=[f"model '{self._client.name}' confidence {mp.confidence:.2f}, {basis}"]))
        return out
