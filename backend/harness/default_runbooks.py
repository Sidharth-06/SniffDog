"""Runbooks the CLI ships with, so a first-time user gets verifiable proposals before fix memory exists.

Each one is a single change, so a canary tests exactly one thing. The server uses its own configurable
set (backend/runbooks.py); these are the same shape and only use actions the Kubernetes executor supports.
"""

from __future__ import annotations


def _rb(rid: str, name: str, description: str, failure: str, action: dict) -> dict:
    return {"id": rid, "name": name, "description": description, "failure_types": [failure],
            "entity_types": ["service", "orchestrator"], "actions": [{**action, "order": 1}],
            "auto_mitigate": False, "confidence_threshold": 0.75, "is_enabled": True}


DEFAULT_RUNBOOKS: list[dict] = [
    _rb("cli-oom-memory", "Raise memory limit 50%", "The container is hitting its memory limit: give it headroom.",
        "oom", {"type": "scale_up", "label": "Raise memory limit by 50%",
                "params": {"resource": "memory", "increment_pct": 50}}),
    _rb("cli-oom-restart", "Restart Deployment", "A restart clears a leak that has built up (temporary).",
        "oom", {"type": "restart_service", "label": "Rolling restart", "params": {}}),
    _rb("cli-crash-restart", "Restart Deployment", "Restart pods stuck in a bad state.",
        "crash", {"type": "restart_service", "label": "Rolling restart", "params": {}}),
    _rb("cli-crash-scale", "Add a replica", "Spread load while the crashing pod recovers.",
        "crash", {"type": "scale_up", "label": "Add one replica", "params": {"resource": "replicas", "increment": 1}}),
    _rb("cli-throttle-scale", "Add a replica", "CPU throttling: spread the load across one more pod.",
        "cpu_throttling", {"type": "scale_up", "label": "Add one replica",
                           "params": {"resource": "replicas", "increment": 1}}),
    _rb("cli-latency-scale", "Add a replica", "Latency from saturation: add capacity.",
        "latency_spike", {"type": "scale_up", "label": "Add one replica",
                          "params": {"resource": "replicas", "increment": 1}}),
]
