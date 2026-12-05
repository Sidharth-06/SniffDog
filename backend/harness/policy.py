"""Safety policy and earned autonomy.

``Policy`` is a hard fence: contracts that violate it are never proposed.
``AutonomyPolicy`` decides whether a fix class has *earned* the right to run
without a per-incident human approval.  Autonomy is capped by configuration and
defaults to ``suggest`` (a human always approves).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from .contract import ActionKind, FixContract
from .memory import ClassStats

SUGGEST = "suggest"
CANARY_AUTO = "canary_auto"


@dataclass
class Policy:
    protected_namespaces: frozenset[str] = frozenset({"kube-system", "kube-public", "kube-node-lease"})
    allowed_namespaces: frozenset[str] | None = None  # None = any non-protected namespace
    max_actions: int = 3
    max_scale_delta: int = 3
    max_replicas: int = 20
    max_memory_increase_pct: float = 100.0
    allow_scale_down: bool = False
    secret_env_pattern: str = r"(?i)(secret|token|passw(or)?d|api[_-]?key|private[_-]?key|credential)"
    allowed_image_registries: frozenset[str] | None = None  # None = any registry

    def _patch_violations(self, patch) -> list[str]:
        out = []
        secret = re.compile(self.secret_env_pattern)
        for key in patch.env:
            if secret.search(key):
                out.append(f"env '{key}' looks like a secret; secrets are not changed through Sniffdog")
        if patch.image and self.allowed_image_registries is not None:
            ok = any(patch.image.startswith(r.rstrip("/") + sep) for r in self.allowed_image_registries for sep in "/:")
            if not ok:
                out.append(f"image '{patch.image}' is not from an allowed registry {sorted(self.allowed_image_registries)}")
        return out

    def violations(self, contract: FixContract, allowed_targets: set[str] | None = None) -> list[str]:
        """Reasons the contract must not run. ``allowed_targets`` pins the blast radius to the incident's workload."""
        out: list[str] = []
        if len(contract.actions) > self.max_actions:
            out.append(f"{len(contract.actions)} actions exceeds limit of {self.max_actions}")
        for a in contract.actions:
            if a.kind in (ActionKind.NOTIFY, ActionKind.MANUAL):
                continue
            if allowed_targets is not None and a.target not in allowed_targets:
                out.append(f"target '{a.target}' is outside the incident's blast radius {sorted(allowed_targets)}")
            if a.namespace in self.protected_namespaces:
                out.append(f"namespace '{a.namespace}' is protected")
            if self.allowed_namespaces is not None and a.namespace not in self.allowed_namespaces:
                out.append(f"namespace '{a.namespace}' is not in the allowed list")
            if a.kind is ActionKind.PATCH_CONTAINER and a.container_patch is not None:
                out.extend(self._patch_violations(a.container_patch))
            if a.kind is ActionKind.SCALE_DEPLOYMENT:
                if "delta" in a.params:
                    delta = int(a.params["delta"])
                    if delta < 0 and not self.allow_scale_down:
                        out.append("scaling down is not permitted")
                    if abs(delta) > self.max_scale_delta:
                        out.append(f"scale delta {delta} exceeds limit of {self.max_scale_delta}")
                elif int(a.params["replicas"]) > self.max_replicas:
                    out.append(f"replicas {a.params['replicas']} exceeds limit of {self.max_replicas}")
            if a.kind is ActionKind.PATCH_MEMORY_LIMIT and float(a.params["increase_pct"]) > self.max_memory_increase_pct:
                out.append(
                    f"memory increase {a.params['increase_pct']}% exceeds limit of {self.max_memory_increase_pct:g}%"
                )
        return out


@dataclass
class AutonomyDecision:
    level: str
    earned: bool
    reasons: list[str] = field(default_factory=list)  # what is still missing

    def to_dict(self) -> dict:
        return {"level": self.level, "earned": self.earned, "reasons": self.reasons}


@dataclass
class AutonomyPolicy:
    max_level: str = SUGGEST
    min_confirmed: int = 5
    min_lower_bound: float = 0.8
    max_recurrence_rate: float = 0.2
    allowed_risk: frozenset[str] = frozenset({"low"})

    @classmethod
    def from_env(cls) -> "AutonomyPolicy":
        level = os.getenv("SNIFFDOG_AUTONOMY_MAX", SUGGEST).strip().lower()
        return cls(max_level=level if level in (SUGGEST, CANARY_AUTO) else SUGGEST)

    def decide(self, contract: FixContract, stats: ClassStats) -> AutonomyDecision:
        missing: list[str] = []
        if contract.needs_human_step:
            missing.append("contains a manual step")
        if contract.risk not in self.allowed_risk:
            missing.append(f"risk '{contract.risk}' is not eligible for autonomy")
        if stats.successes < self.min_confirmed:
            missing.append(f"{self.min_confirmed - stats.successes} more confirmed run(s) needed")
        if stats.trials and stats.lower_bound < self.min_lower_bound:
            missing.append(f"success lower bound {stats.lower_bound:.2f} < {self.min_lower_bound:.2f}")
        if stats.recurrence_rate > self.max_recurrence_rate:
            missing.append(f"recurrence rate {stats.recurrence_rate:.0%} too high")
        if self.max_level != CANARY_AUTO:
            missing.append("autonomy disabled by configuration (SNIFFDOG_AUTONOMY_MAX)")
        earned = not missing
        return AutonomyDecision(level=CANARY_AUTO if earned else SUGGEST, earned=earned, reasons=missing)
