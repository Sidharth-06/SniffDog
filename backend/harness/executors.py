"""Executors apply, snapshot and roll back actions.

``K8sDeploymentExecutor`` talks to a real cluster (server-side dry-run first).
``SimulatedExecutor`` changes nothing real and says so: outcomes it produces are
tagged ``simulated`` and are not counted as learning evidence by default.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as _dt
import logging
import math
import re
from dataclasses import dataclass, field
from typing import Callable, Protocol

from .causal import FRESH_VS_AGED, TWO_ARM, arm_names, clone_blockers
from .container_patch import apply_container_patch
from .contract import AUTOMATABLE_KINDS, Action, ActionKind, FixContract

logger = logging.getLogger(__name__)

ARM_LABEL = "sniffdog.io/arm"
CONTRACT_LABEL = "sniffdog.io/contract"


@dataclass
class ActionResult:
    ok: bool
    detail: str = ""
    data: dict = field(default_factory=dict)


class Executor(Protocol):
    name: str
    simulated: bool

    async def snapshot(self, action: Action) -> dict: ...
    async def dry_run(self, action: Action, snapshot: dict) -> ActionResult: ...
    async def dry_run_rollback(self, action: Action, snapshot: dict) -> ActionResult: ...
    async def apply(self, action: Action, snapshot: dict) -> ActionResult: ...
    async def rollback(self, action: Action, snapshot: dict) -> ActionResult: ...


# ── k8s quantities ────────────────────────────────────────────────────────

_SUFFIX = {
    "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4,
    "k": 1000, "K": 1000, "M": 1000**2, "G": 1000**3, "T": 1000**4,
}
_QTY = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([A-Za-z]*)$")


def parse_quantity(q: str) -> int:
    m = _QTY.match(str(q).strip())
    if not m:
        raise ValueError(f"unsupported quantity: {q!r}")
    num, suffix = float(m.group(1)), m.group(2)
    if suffix and suffix not in _SUFFIX:
        raise ValueError(f"unsupported quantity suffix: {q!r}")
    return int(num * _SUFFIX.get(suffix, 1))


def format_quantity(n_bytes: int) -> str:
    return f"{math.ceil(n_bytes / 1024**2)}Mi"


def _target_replicas(action: Action, current: int) -> int:
    p = action.params
    return int(p["replicas"]) if "replicas" in p else current + int(p["delta"])


class K8sDeploymentExecutor:
    """Deployment-level actions via the Kubernetes AppsV1 API (duck-typed ``apps_v1``)."""

    name = "kubernetes"
    simulated = False

    def __init__(self, apps_v1, core_v1=None) -> None:
        self._apps = apps_v1
        self._core = core_v1  # Services decide whether a workload serves traffic (clone safety)

    async def _call(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def snapshot(self, action: Action) -> dict:
        if action.kind not in (
            ActionKind.RESTART_DEPLOYMENT, ActionKind.SCALE_DEPLOYMENT, ActionKind.PATCH_MEMORY_LIMIT,
            ActionKind.PATCH_CONTAINER,
        ):
            return {}
        dep = await self._call(self._apps.read_namespaced_deployment, action.target, action.namespace)
        if action.kind is ActionKind.PATCH_CONTAINER:  # the whole container list: apply and undo replace one
            spec = _api_dict(dep)["spec"]
            return {"replicas": spec.get("replicas"),
                    "pod_spec": {"containers": copy.deepcopy(spec["template"]["spec"].get("containers") or [])}}
        limits = {}
        for c in dep.spec.template.spec.containers:
            lim = getattr(getattr(c, "resources", None), "limits", None) or {}
            limits[c.name] = lim.get("memory")
        return {"replicas": dep.spec.replicas, "memory_limits": limits}

    def _patch_body(self, action: Action, snap: dict) -> tuple[str, dict]:
        """('scale'|'deployment', body) for an action, raising ValueError when it cannot be built."""
        if action.kind is ActionKind.RESTART_DEPLOYMENT:
            ts = _dt.datetime.now(_dt.timezone.utc).isoformat()
            body = {"spec": {"template": {"metadata": {"annotations": {"sniffdog.ai/restartedAt": ts}}}}}
            return "deployment", body
        if action.kind is ActionKind.SCALE_DEPLOYMENT:
            current = snap.get("replicas")
            if current is None:
                raise ValueError("deployment has no replica count")
            return "scale", {"spec": {"replicas": _target_replicas(action, int(current))}}
        if action.kind is ActionKind.PATCH_MEMORY_LIMIT:
            limits: dict = snap.get("memory_limits", {})
            container = action.params.get("container") or next(iter(limits), None)
            current = limits.get(container) if container else None
            if not current:
                raise ValueError("container has no memory limit to increase")
            new = format_quantity(parse_quantity(current) * (1 + float(action.params["increase_pct"]) / 100))
            body = {"spec": {"template": {"spec": {"containers": [
                {"name": container, "resources": {"limits": {"memory": new}}}
            ]}}}}
            return "deployment", body
        if action.kind is ActionKind.PATCH_CONTAINER:
            idx, patched = self._patched_container(action, snap)
            return "deployment", [{"op": "replace", "path": f"/spec/template/spec/containers/{idx}", "value": patched}]
        raise ValueError(f"{action.kind.value} is not executable by the Kubernetes executor")

    @staticmethod
    def _patched_container(action: Action, snap: dict) -> tuple[int, dict]:
        pod_spec = snap.get("pod_spec") or {"containers": []}
        out = apply_container_patch(pod_spec, action.container_patch)  # raises PatchError naming the real containers
        idx = next(i for i, c in enumerate(out["containers"]) if c.get("name") == action.container_patch.container)
        return idx, out["containers"][idx]

    async def dry_run(self, action: Action, snapshot: dict) -> ActionResult:
        try:
            kind, body = self._patch_body(action, snapshot)
            if kind == "scale":
                await self._call(
                    self._apps.patch_namespaced_deployment_scale, action.target, action.namespace, body, dry_run="All"
                )
            else:
                await self._call(
                    self._apps.patch_namespaced_deployment, action.target, action.namespace, body, dry_run="All"
                )
            return ActionResult(True, "server-side dry-run accepted", {"body": body})
        except Exception as exc:  # ApiException, ValueError, transport errors
            return ActionResult(False, f"dry-run rejected: {exc}")

    async def apply(self, action: Action, snapshot: dict) -> ActionResult:
        try:
            kind, body = self._patch_body(action, snapshot)
            if kind == "scale":
                await self._call(self._apps.patch_namespaced_deployment_scale, action.target, action.namespace, body)
            else:
                await self._call(self._apps.patch_namespaced_deployment, action.target, action.namespace, body)
            return ActionResult(True, f"applied {action.kind.value} to {action.namespace}/{action.target}", {"body": body})
        except Exception as exc:
            return ActionResult(False, f"apply failed: {exc}")

    def _rollback_body(self, action: Action, snapshot: dict) -> tuple[str, dict, str] | None:
        """('scale'|'deployment', body, description) that undoes ``action``; None when nothing to undo."""
        if action.kind is ActionKind.SCALE_DEPLOYMENT and snapshot.get("replicas") is not None:
            n = int(snapshot["replicas"])
            return "scale", {"spec": {"replicas": n}}, f"scaled back to {n} replicas"
        if action.kind is ActionKind.PATCH_MEMORY_LIMIT:
            limits = snapshot.get("memory_limits", {})
            container = action.params.get("container") or next(iter(limits), None)
            if container is None:
                raise ValueError("no container recorded in snapshot")
            # None deletes the key under strategic-merge-patch, restoring "no limit".
            body = {"spec": {"template": {"spec": {"containers": [
                {"name": container, "resources": {"limits": {"memory": limits.get(container)}}}
            ]}}}}
            return "deployment", body, f"memory limit restored to {limits.get(container)}"
        if action.kind is ActionKind.PATCH_CONTAINER:
            idx, _ = self._patched_container(action, snapshot)
            original = snapshot["pod_spec"]["containers"][idx]
            body = [{"op": "replace", "path": f"/spec/template/spec/containers/{idx}", "value": original}]
            return "deployment", body, f"container '{original.get('name')}' restored"
        return None

    async def dry_run_rollback(self, action: Action, snapshot: dict) -> ActionResult:
        """Server-side dry-run of the undo patch: an action whose rollback is rejected must not run."""
        try:
            built = self._rollback_body(action, snapshot)
            if built is None:
                note = ("restart is not reversible" if action.kind is ActionKind.RESTART_DEPLOYMENT
                        else "nothing to roll back")
                return ActionResult(True, note)
            kind, body, _ = built
            fn = (self._apps.patch_namespaced_deployment_scale if kind == "scale"
                  else self._apps.patch_namespaced_deployment)
            await self._call(fn, action.target, action.namespace, body, dry_run="All")
            return ActionResult(True, "rollback patch accepted by server-side dry-run")
        except Exception as exc:
            return ActionResult(False, f"rollback would be rejected: {exc}")

    async def rollback(self, action: Action, snapshot: dict) -> ActionResult:
        try:
            built = self._rollback_body(action, snapshot)
            if built is None:
                note = ("restart is not reversible; nothing to roll back"
                        if action.kind is ActionKind.RESTART_DEPLOYMENT else "nothing to roll back")
                return ActionResult(True, note)
            kind, body, done = built
            fn = (self._apps.patch_namespaced_deployment_scale if kind == "scale"
                  else self._apps.patch_namespaced_deployment)
            await self._call(fn, action.target, action.namespace, body)
            return ActionResult(True, done)
        except Exception as exc:
            return ActionResult(False, f"rollback failed: {exc}")

    # ── causal canary arms ────────────────────────────────────────────────
    # Arms are clone Deployments whose pods carry the original pod labels (so the Service sends them
    # the same traffic) plus arm/contract markers. The original Deployment is never modified here.

    @staticmethod
    def arm_entity(namespace: str, name: str) -> str:
        from .prometheus import k8s_entity_id

        return k8s_entity_id(namespace, name)

    async def clone_blockers(self, namespace: str, name: str) -> list[str]:
        """Why this workload must not be cloned (see causal.clone_blockers); unknown counts as unsafe."""
        if self._core is None:
            return ["cannot tell whether it is safe to clone (no read access to Services)"]
        try:
            dep = await self._call(self._apps.read_namespaced_deployment, name, namespace)
            svcs = await self._call(self._core.list_namespaced_service, namespace)
            items = _api_dict(svcs).get("items") or []
            return clone_blockers(_api_dict(dep), items)
        except Exception as exc:
            return [f"cannot tell whether it is safe to clone ({exc})"]

    def _arm_plan(self, contract: FixContract, design: str) -> dict:
        actions = [a for a in contract.actions if a.kind in AUTOMATABLE_KINDS]
        ns, dep = actions[0].namespace, actions[0].target
        names = arm_names(contract)
        treatment = {"name": names["treatment"], "entity": self.arm_entity(ns, names["treatment"])}
        if design == FRESH_VS_AGED:  # fresh pods of the unchanged template vs the pods already running
            control = {"name": dep, "entity": self.arm_entity(ns, dep), "existing": True}
        else:
            control = {"name": names["baseline"], "entity": self.arm_entity(ns, names["baseline"])}
        return {"design": design, "namespace": ns, "source": dep, "treatment": treatment, "control": control}

    def _arm_bodies(self, contract: FixContract, design: str, original, snapshots: dict, replicas: int) -> list[dict]:
        plan = self._arm_plan(contract, design)
        src = _api_dict(original)
        bodies = []
        for role, arm in (("treatment", plan["treatment"]), ("baseline", plan["control"])):
            if arm.get("existing"):
                continue
            spec = copy.deepcopy(src["spec"])
            marks = {ARM_LABEL: role, CONTRACT_LABEL: contract.id[:63]}
            tmeta = spec["template"].setdefault("metadata", {})
            tmeta["labels"] = {**(tmeta.get("labels") or {}), **marks}
            selector = spec.get("selector") or {}
            spec["selector"] = {**selector, "matchLabels": {**(selector.get("matchLabels") or {}), **marks}}
            spec["replicas"] = replicas
            spec.pop("paused", None)
            if role == "treatment" and design == TWO_ARM:
                for i, a in enumerate(contract.actions):
                    if a.kind is ActionKind.PATCH_MEMORY_LIMIT:
                        self._set_memory_limit(spec, a, snapshots.get(str(i), {}))
                    elif a.kind is ActionKind.PATCH_CONTAINER:
                        spec["template"]["spec"] = apply_container_patch(spec["template"]["spec"], a.container_patch)
            bodies.append({
                "apiVersion": "apps/v1", "kind": "Deployment",
                # Deliberately not the original's metadata labels: GitOps tracking labels (e.g. Argo CD's
                # app.kubernetes.io/instance) would make the controller adopt or prune the clone.
                "metadata": {"name": arm["name"], "namespace": plan["namespace"],
                             "labels": {**marks, "app.kubernetes.io/managed-by": "sniffdog"},
                             "annotations": {"sniffdog.io/source-deployment": plan["source"],
                                             "sniffdog.io/purpose": "causal canary arm; safe to delete"}},
                "spec": spec,
            })
        return bodies

    def _set_memory_limit(self, spec: dict, action: Action, snap: dict) -> None:
        _, body = self._patch_body(action, snap)
        change = body["spec"]["template"]["spec"]["containers"][0]
        for c in spec["template"]["spec"]["containers"]:
            if c.get("name") == change["name"]:
                c.setdefault("resources", {}).setdefault("limits", {})["memory"] = change["resources"]["limits"]["memory"]
                return
        raise ValueError(f"container {change['name']!r} not found in the pod template")

    async def dry_run_arms(self, contract: FixContract, snapshots: dict, design: str, *, replicas: int) -> ActionResult:
        try:
            plan = self._arm_plan(contract, design)
            original = await self._call(self._apps.read_namespaced_deployment, plan["source"], plan["namespace"])
            for body in self._arm_bodies(contract, design, original, snapshots, replicas):
                await self._call(self._apps.create_namespaced_deployment, plan["namespace"], body, dry_run="All")
            return ActionResult(True, "canary arms accepted by server-side dry-run")
        except Exception as exc:
            return ActionResult(False, f"canary arms rejected: {exc}")

    async def create_arms(self, contract: FixContract, snapshots: dict, design: str, *, replicas: int) -> dict:
        plan = self._arm_plan(contract, design)
        original = await self._call(self._apps.read_namespaced_deployment, plan["source"], plan["namespace"])
        for body in self._arm_bodies(contract, design, original, snapshots, replicas):
            await self._call(self._apps.create_namespaced_deployment, plan["namespace"], body)
        return {**plan, "replicas": replicas}

    async def arms_ready(self, arms: dict) -> bool:
        for arm in (arms["treatment"], arms["control"]):
            st = await self._call(self._apps.read_namespaced_deployment_status, arm["name"], arms["namespace"])
            status = _api_dict(st).get("status") or {}
            if (status.get("availableReplicas") or 0) < 1:
                return False
        return True

    async def containers(self, namespace: str, name: str) -> list[str] | None:
        try:
            dep = await self._call(self._apps.read_namespaced_deployment, name, namespace)
        except Exception:
            return None  # unknown here; the server-side dry-run reports it later
        from .container_patch import container_names

        return container_names(_api_dict(dep))

    async def arm_problem(self, arms: dict) -> str | None:
        """Why the treatment arm's pods are not running (e.g. 'ImagePullBackOff (...)'), if Kubernetes says."""
        if self._core is None:
            return None
        try:
            dep = _api_dict(await self._call(self._apps.read_namespaced_deployment, arms["treatment"]["name"],
                                             arms["namespace"]))
            labels = (dep["spec"].get("selector") or {}).get("matchLabels") or {}
            pods = await self._call(self._core.list_namespaced_pod, arms["namespace"],
                                    label_selector=",".join(f"{k}={v}" for k, v in labels.items()))
            for pod in _api_dict(pods).get("items") or []:
                for st in (pod.get("status") or {}).get("containerStatuses") or []:
                    waiting = (st.get("state") or {}).get("waiting") or {}
                    if waiting.get("reason"):
                        msg = (waiting.get("message") or "")[:160]
                        return f"{waiting['reason']} ({msg})" if msg else waiting["reason"]
        except Exception as exc:  # diagnosis is best effort; the verdict stands without it
            logger.info("could not read canary arm pods: %s", exc)
        return None

    async def delete_arms(self, arms: dict) -> list[str]:
        """Idempotent: removes whichever clones exist (never the original Deployment)."""
        out = []
        for arm in (arms["treatment"], arms["control"]):
            if arm.get("existing"):
                continue
            try:
                await self._call(self._apps.delete_namespaced_deployment, arm["name"], arms["namespace"],
                                 propagation_policy="Background")
                out.append(f"deleted canary arm {arms['namespace']}/{arm['name']}")
            except Exception as exc:
                if getattr(exc, "status", None) == 404:
                    continue
                out.append(f"could not delete canary arm {arm['name']}: {exc}")
        return out

    def planned_arms(self, contract: FixContract, design: str) -> dict:
        """The arms a run would create, for clean-up after a crash mid-creation."""
        return self._arm_plan(contract, design)


def _api_dict(obj) -> dict:
    """A Kubernetes object as its API JSON (camelCase), whether it came as a model or a dict."""
    if isinstance(obj, dict):
        return copy.deepcopy(obj)
    from kubernetes.client import ApiClient

    return ApiClient().sanitize_for_serialization(obj)


class SimulatedExecutor:
    """In-memory 'cluster'. Never touches real infrastructure."""

    name = "simulated"
    simulated = True

    def __init__(self, on_apply: Callable[[Action], None] | None = None,
                 on_arms: Callable[[dict], None] | None = None) -> None:
        self.state: dict[tuple[str, str], dict] = {}
        self.applied: list[Action] = []
        self.rolled_back: list[Action] = []
        self.arms: dict[str, dict] = {}
        self.unsafe_to_clone: dict[tuple[str, str], list[str]] = {}  # (namespace, name) -> reasons (tests, demos)
        self.container_lists: dict[tuple[str, str], list[str]] = {}  # None = unknown (no container check)
        self._on_apply = on_apply
        self._on_arms = on_arms

    def seed(self, namespace: str, name: str, *, replicas: int = 2, memory_mb: int = 512,
             containers: tuple[str, ...] | None = None) -> None:
        self.state[(namespace, name)] = {"replicas": replicas, "memory_mb": memory_mb}
        if containers is not None:
            self.container_lists[(namespace, name)] = list(containers)

    async def containers(self, namespace: str, name: str) -> list[str] | None:
        return self.container_lists.get((namespace, name))

    def _dep(self, action: Action) -> dict:
        return self.state.setdefault((action.namespace, action.target), {"replicas": 2, "memory_mb": 512})

    async def snapshot(self, action: Action) -> dict:
        return copy.deepcopy(self._dep(action))

    async def dry_run(self, action: Action, snapshot: dict) -> ActionResult:
        return ActionResult(True, "simulated dry-run (nothing validated against a real cluster)")

    async def dry_run_rollback(self, action: Action, snapshot: dict) -> ActionResult:
        return ActionResult(True, "simulated rollback check (nothing validated against a real cluster)")

    async def apply(self, action: Action, snapshot: dict) -> ActionResult:
        # Targets derive from the pre-change snapshot, so re-applying after a crash is idempotent.
        dep = self._dep(action)
        if action.kind is ActionKind.SCALE_DEPLOYMENT:
            dep["replicas"] = _target_replicas(action, snapshot["replicas"])
        elif action.kind is ActionKind.PATCH_MEMORY_LIMIT:
            dep["memory_mb"] = int(snapshot["memory_mb"] * (1 + float(action.params["increase_pct"]) / 100))
        elif action.kind is ActionKind.PATCH_CONTAINER:
            dep.setdefault("containers", {})[action.container_patch.container] = action.container_patch.model_dump()
        self.applied.append(action)
        if self._on_apply:
            self._on_apply(action)
        return ActionResult(True, f"[simulated] applied {action.kind.value} to {action.target}")

    async def rollback(self, action: Action, snapshot: dict) -> ActionResult:
        self.state[(action.namespace, action.target)] = copy.deepcopy(snapshot)
        self.rolled_back.append(action)
        return ActionResult(True, f"[simulated] rolled back {action.kind.value} on {action.target}")

    # causal canary arms, in memory: same plan shape as the Kubernetes executor
    arm_entity = staticmethod(K8sDeploymentExecutor.arm_entity)
    _arm_plan = K8sDeploymentExecutor._arm_plan
    planned_arms = K8sDeploymentExecutor.planned_arms

    async def clone_blockers(self, namespace: str, name: str) -> list[str]:
        return list(self.unsafe_to_clone.get((namespace, name), []))

    async def dry_run_arms(self, contract: FixContract, snapshots: dict, design: str, *, replicas: int) -> ActionResult:
        return ActionResult(True, "simulated canary arms (nothing validated against a real cluster)")

    async def create_arms(self, contract: FixContract, snapshots: dict, design: str, *, replicas: int) -> dict:
        plan = self._arm_plan(contract, design)
        for role, arm in (("treatment", plan["treatment"]), ("baseline", plan["control"])):
            if not arm.get("existing"):
                self.arms[arm["name"]] = {"role": role, "contract": contract.id, "replicas": replicas}
        if self._on_arms:
            self._on_arms(plan)
        return {**plan, "replicas": replicas}

    async def arms_ready(self, arms: dict) -> bool:
        return all(a.get("existing") or a["name"] in self.arms
                   for a in (arms["treatment"], arms["control"]))

    async def delete_arms(self, arms: dict) -> list[str]:
        out = []
        for a in (arms["treatment"], arms["control"]):
            if not a.get("existing") and self.arms.pop(a["name"], None) is not None:
                out.append(f"[simulated] deleted canary arm {a['name']}")
        return out
