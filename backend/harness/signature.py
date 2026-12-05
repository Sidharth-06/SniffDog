"""Incident signatures: a compact, comparable description of *what an incident looked like*.

Memory retrieval is keyed on structure (failure type, entity, which metrics moved
in which direction, causal edges) rather than on text embeddings, so a recalled
fix can be explained ("same service, same metrics rising, 4 prior incidents").
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

# pod / replicaset hash suffixes: "checkout-api-7d9f8b6c4-xkp2r" -> "checkout-api".
# Both segments must contain a digit so real words ("gateway-stage") survive.
_POD_SUFFIX = re.compile(r"-(?=[a-z0-9]*\d)[a-z0-9]{6,10}-(?=[a-z0-9]*\d)[a-z0-9]{5}$")
_ORDINAL_SUFFIX = re.compile(r"-\d+$")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_entity_name(name: str) -> str:
    name = (name or "").strip().lower()
    name = _POD_SUFFIX.sub("", name)
    name = _ORDINAL_SUFFIX.sub("", name)
    return name


def normalize_metric(metric: str) -> str:
    return _NON_ALNUM.sub("_", (metric or "").strip().lower()).strip("_")


@dataclass(frozen=True)
class IncidentSignature:
    failure_type: str
    entity_type: str
    entity_name: str
    metrics: frozenset[str] = field(default_factory=frozenset)  # "memory_usage:up"
    causal: frozenset[str] = field(default_factory=frozenset)  # "cpu_usage->latency"

    @classmethod
    def from_prediction(cls, prediction: dict) -> "IncidentSignature":
        metrics: set[str] = set()
        for rc in prediction.get("root_cause_attribution") or []:
            key = normalize_metric(rc.get("metric_key") or rc.get("metric", ""))
            if not key:
                continue
            try:
                delta = float(rc.get("currentValue", 0)) - float(rc.get("previousValue", 0))
            except (TypeError, ValueError):
                delta = 0.0
            metrics.add(f"{key}:{'down' if delta < 0 else 'up'}")

        causal: set[str] = set()
        chains = (prediction.get("ml_insights") or {}).get("causal_chains") or []
        for chain in chains:
            cause, effect = normalize_metric(chain.get("cause", "")), normalize_metric(chain.get("effect", ""))
            if cause and effect:
                causal.add(f"{cause}->{effect}")

        return cls(
            failure_type=(prediction.get("failure_type") or "unknown").lower(),
            entity_type=(prediction.get("entity_type") or "").lower(),
            entity_name=normalize_entity_name(prediction.get("entity_name", "")),
            metrics=frozenset(metrics),
            causal=frozenset(causal),
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "failure_type": self.failure_type,
                "entity_type": self.entity_type,
                "entity_name": self.entity_name,
                "metrics": sorted(self.metrics),
                "causal": sorted(self.causal),
            }
        )

    @classmethod
    def from_json(cls, raw: str) -> "IncidentSignature":
        d = json.loads(raw)
        return cls(
            failure_type=d["failure_type"],
            entity_type=d.get("entity_type", ""),
            entity_name=d.get("entity_name", ""),
            metrics=frozenset(d.get("metrics", [])),
            causal=frozenset(d.get("causal", [])),
        )


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def similarity(a: IncidentSignature, b: IncidentSignature) -> float:
    """0..1. A different failure type is never similar: the fix space does not transfer."""
    if a.failure_type != b.failure_type:
        return 0.0
    score = 0.35
    score += 0.10 if a.entity_type == b.entity_type else 0.0
    score += 0.20 if a.entity_name and a.entity_name == b.entity_name else 0.0
    score += 0.25 * _jaccard(a.metrics, b.metrics)
    score += 0.10 * _jaccard(a.causal, b.causal)
    return round(min(score, 1.0), 4)
