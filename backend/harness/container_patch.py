"""Apply a ContainerPatch to a pod spec: the one place that knows how image, env and resources change.

Pure functions over the Kubernetes API's JSON (camelCase dicts), so the executors, the canary arms and
the GitOps writer all change a container the same way.
"""

from __future__ import annotations

import copy

from .contract import ContainerPatch


class PatchError(ValueError):
    """The patch cannot be applied to this pod spec (e.g. no such container)."""


def container_names(deployment: dict) -> list[str]:
    containers = (((deployment.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []
    return [c.get("name", "") for c in containers]


def apply_container_patch(pod_spec: dict, patch: ContainerPatch) -> dict:
    """A copy of ``pod_spec`` with ``patch`` applied to its named container."""
    out = copy.deepcopy(pod_spec)
    containers = out.get("containers") or []
    target = next((c for c in containers if c.get("name") == patch.container), None)
    if target is None:
        names = ", ".join(c.get("name", "?") for c in containers) or "no containers"
        raise PatchError(f"no container '{patch.container}' in this workload; it has: {names}")
    if patch.image:
        target["image"] = patch.image
    if patch.env:
        env = [e for e in (target.get("env") or []) if e.get("name") not in patch.env]
        env += [{"name": k, "value": v} for k, v in patch.env.items() if v is not None]
        target["env"] = env
    for section, values in patch.resources.items():
        if values:
            target.setdefault("resources", {}).setdefault(section, {}).update(values)
    return out
