"""Fix contracts: the unit of work in the Sniffdog harness.

A fix is not a patch, it is a falsifiable experiment. A contract states what we
believe is wrong (hypothesis), what we will change (actions), and what the
telemetry must do afterwards (expectations, with deadlines).  If the telemetry
does not follow the prediction the hypothesis is refuted and the change is rolled
back, so every attempt produces a labelled outcome the memory can learn from.

The pydantic models double as the JSON schema a fine-tuned model is constrained
to when it proposes fixes (see ``ModelProposalSet``).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
import re
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class ActionKind(str, Enum):
    RESTART_DEPLOYMENT = "restart_deployment"
    SCALE_DEPLOYMENT = "scale_deployment"
    PATCH_MEMORY_LIMIT = "patch_memory_limit"
    PATCH_CONTAINER = "patch_container"  # another agent's change: image / env / resources of one container
    NOTIFY = "notify"
    MANUAL = "manual"  # needs a human; the harness will not execute it


AUTOMATABLE_KINDS = frozenset(
    {ActionKind.RESTART_DEPLOYMENT, ActionKind.SCALE_DEPLOYMENT, ActionKind.PATCH_MEMORY_LIMIT,
     ActionKind.PATCH_CONTAINER}
)

_QUANTITY = re.compile(r"^[0-9]+(\.[0-9]+)?(m|Mi|Gi|Ki)?$")


class ContainerPatch(BaseModel):
    """What may change in one container: its image, env vars (None = unset), requests/limits."""

    container: str = Field(min_length=1, max_length=63)
    image: str | None = None
    env: dict[str, str | None] = Field(default_factory=dict)
    resources: dict[Literal["requests", "limits"], dict[Literal["cpu", "memory"], str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self) -> "ContainerPatch":
        if not (self.image or self.env or any(self.resources.values())):
            raise ValueError(f"the patch for container '{self.container}' changes nothing: give image, env or resources")
        for section, values in self.resources.items():
            for name, qty in values.items():
                if not _QUANTITY.match(qty):
                    raise ValueError(f"resources.{section}.{name}='{qty}' is not a Kubernetes quantity (e.g. 512Mi, 250m)")
        return self


class Action(BaseModel):
    kind: ActionKind
    target: str = Field(min_length=1, max_length=253, description="Deployment name (or channel for notify)")
    namespace: str = "default"
    params: dict[str, int | float | str | bool] = Field(default_factory=dict)
    description: str = ""
    container_patch: ContainerPatch | None = None

    @model_validator(mode="after")
    def _check_params(self) -> "Action":
        p = self.params
        if (self.kind is ActionKind.PATCH_CONTAINER) != (self.container_patch is not None):
            raise ValueError("patch_container needs container_patch, and only patch_container may have one")
        if self.kind is ActionKind.SCALE_DEPLOYMENT:
            has_delta, has_abs = "delta" in p, "replicas" in p
            if has_delta == has_abs:
                raise ValueError("scale_deployment needs exactly one of params.delta or params.replicas")
            key = "delta" if has_delta else "replicas"
            if isinstance(p[key], bool) or not isinstance(p[key], int):
                raise ValueError(f"params.{key} must be an integer")
            if key == "replicas" and p[key] < 0:
                raise ValueError("params.replicas must be >= 0")
        elif self.kind is ActionKind.PATCH_MEMORY_LIMIT:
            pct = p.get("increase_pct")
            if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 < pct <= 100:
                raise ValueError("patch_memory_limit needs params.increase_pct in (0, 100]")
        return self


class Comparator(str, Enum):
    LT = "lt"
    LE = "le"
    GT = "gt"
    GE = "ge"
    DROP_PCT = "drop_pct"  # fell by >= value % relative to the pre-fix baseline
    RISE_PCT = "rise_pct"  # rose by >= value % relative to the pre-fix baseline

    @property
    def is_relative(self) -> bool:
        return self in (Comparator.DROP_PCT, Comparator.RISE_PCT)


def holds(comparator: Comparator, value: float, observed: float, baseline: float | None) -> bool:
    """Does ``observed`` satisfy ``comparator value`` (relative ones vs. ``baseline``)?"""
    if comparator is Comparator.LT:
        return observed < value
    if comparator is Comparator.LE:
        return observed <= value
    if comparator is Comparator.GT:
        return observed > value
    if comparator is Comparator.GE:
        return observed >= value
    if baseline is None:
        return False
    denom = max(abs(baseline), 1e-9)
    if comparator is Comparator.DROP_PCT:
        return (baseline - observed) / denom * 100.0 >= value
    return (observed - baseline) / denom * 100.0 >= value  # RISE_PCT


class Expectation(BaseModel):
    """A prediction the telemetry must satisfy for the hypothesis to stand."""

    metric: str = Field(min_length=1)
    comparator: Comparator
    value: float
    within_seconds: int = Field(ge=1, le=3600, description="Deadline for the condition to first hold")
    sustain_seconds: int = Field(default=0, ge=0, le=900, description="Then it must keep holding this long")
    entity_id: str | None = None  # defaults to the incident entity


class AbortCondition(BaseModel):
    """If this becomes true after the grace period the change is rolled back immediately."""

    metric: str = Field(min_length=1)
    comparator: Comparator
    value: float
    grace_seconds: int = Field(default=0, ge=0, le=900)
    entity_id: str | None = None


Source = Literal["memory", "runbook", "model", "human", "agent"]
Risk = Literal["low", "medium", "high"]


class Outcome(str, Enum):
    CONFIRMED = "confirmed"  # expectations held: hypothesis supported
    REFUTED = "refuted"  # deadline passed with data and the expectation did not hold
    ABORTED = "aborted"  # abort condition tripped: the change made things worse
    INCONCLUSIVE = "inconclusive"  # telemetry vanished: nothing can be concluded
    BLOCKED = "blocked"  # policy / unverifiable / needs human, never applied
    FAILED_TO_APPLY = "failed_to_apply"
    REJECTED = "rejected"  # a human said no


# Outcomes that count as a real trial of the hypothesis (and so feed memory statistics).
TRIAL_OUTCOMES = frozenset({Outcome.CONFIRMED, Outcome.REFUTED, Outcome.ABORTED})


class Evidence(str, Enum):
    SIMULATED = "simulated"  # nothing real was changed; never counted as learning by default
    CANARY = "canary"  # a real change was applied and observed against real telemetry (before/after)
    CAUSAL = "causal"  # a controlled canary: treatment vs control arms under the same traffic
    HUMAN = "human"  # an operator applied the fix and attested recovery (no telemetry verdict)


REAL_EVIDENCE = frozenset({Evidence.CANARY, Evidence.CAUSAL})  # a real change judged on real telemetry


class FixContract(BaseModel):
    id: str = Field(default_factory=lambda: "fc_" + uuid.uuid4().hex[:12])
    incident_id: str = ""
    entity_id: str = ""
    failure_type: str = ""
    hypothesis: str = Field(min_length=3)
    rationale: str = ""
    source: Source = "runbook"
    source_ref: str = ""
    actions: list[Action] = Field(min_length=1, max_length=5)
    expectations: list[Expectation] = Field(min_length=1, max_length=5)
    abort_if: list[AbortCondition] = Field(default_factory=list, max_length=5)
    risk: Risk = "medium"
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def fix_class(self) -> str:
        kinds = "+".join(sorted({a.kind.value for a in self.actions}))
        return f"{self.failure_type or 'unknown'}:{kinds}"

    @property
    def needs_human_step(self) -> bool:
        return any(a.kind is ActionKind.MANUAL for a in self.actions)

    def observed_metrics(self) -> list[tuple[str, str]]:
        """Every (entity_id, metric) the verdict depends on."""
        seen: list[tuple[str, str]] = []
        for item in [*self.expectations, *self.abort_if]:
            key = (item.entity_id or self.entity_id, item.metric)
            if key not in seen:
                seen.append(key)
        return seen

    def summary(self) -> str:
        acts = ", ".join(f"{a.kind.value}({a.target})" for a in self.actions)
        exps = "; ".join(
            f"{e.metric} {e.comparator.value} {e.value:g} within {e.within_seconds}s" for e in self.expectations
        )
        return f"{acts} -> expect {exps}"


class ModelProposal(BaseModel):
    """What a model is asked to emit. Server-assigned fields (id, incident...) are excluded."""

    hypothesis: str = Field(min_length=3)
    rationale: str = ""
    actions: list[Action] = Field(min_length=1, max_length=5)
    expectations: list[Expectation] = Field(min_length=1, max_length=5)
    abort_if: list[AbortCondition] = Field(default_factory=list, max_length=5)
    risk: Risk = "medium"
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)

    def to_contract(self, *, incident_id: str, entity_id: str, failure_type: str, source_ref: str) -> FixContract:
        return FixContract(
            incident_id=incident_id,
            entity_id=entity_id,
            failure_type=failure_type,
            source="model",
            source_ref=source_ref,
            **self.model_dump(),
        )


class ModelProposalSet(BaseModel):
    proposals: list[ModelProposal] = Field(min_length=1, max_length=5)


def model_output_schema() -> dict:
    """JSON schema for constrained decoding (vLLM guided JSON / OpenAI json_schema)."""
    return ModelProposalSet.model_json_schema()
