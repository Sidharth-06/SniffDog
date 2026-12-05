"""Read-only views of the cluster and of Prometheus, shaped for an agent's context window.

Nothing here can change anything: list/read calls only. Log lines go through the runtime's
injection boundary filter and secret redaction before any model sees them, and every result is
capped so one noisy pod cannot flood the context.
"""

from __future__ import annotations

import functools
import json
import os
import time
from datetime import datetime, timezone

from backend.harness import kube
from backend.harness.model import sanitize_log_lines
from backend.harness.redaction import redact

MAX_CHARS = 6000
DOWN_SECONDS = 20  # after a connection-level failure, answer the same way at once instead of trying again


class ToolProblem(RuntimeError):
    """A failure to give the agent in plain words: what is wrong and what to do. ``lasting`` means the next
    call would fail the same way, so the agent should stop trying and tell the person."""

    def __init__(self, problem: str, fix: str = "", lasting: bool = False) -> None:
        super().__init__(f"{problem} {fix}".strip())
        self.problem, self.fix, self.lasting = problem, fix, lasting


def _explained(fn):
    """Cluster reads raise ToolProblem for the failures a person can fix; a dead connection is remembered briefly."""

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        if self._down and time.monotonic() < self._down[0]:
            raise self._down[1]
        try:
            return fn(self, *args, **kwargs)
        except ToolProblem:
            raise
        except Exception as exc:  # noqa: BLE001
            lasting = kube.is_connection_problem(exc)
            if not lasting and getattr(exc, "status", None) is None:
                raise  # not the cluster's doing: let the caller report it as it is
            problem, fix = kube.explain(exc, context=kube.current_context())
            err = ToolProblem(problem, fix, lasting)
            if lasting:
                self._down = (time.monotonic() + DOWN_SECONDS, err)
            raise err from exc

    return wrapper


def _cap(text: str) -> str:
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + f"\n… [{len(text) - MAX_CHARS} more chars truncated]"


def _age(ts) -> str:
    if not ts:
        return "-"
    secs = (datetime.now(timezone.utc) - ts).total_seconds()
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{int(secs // n)}{unit}"
    return f"{int(secs)}s"


class ClusterReader:
    def __init__(self, core=None, apps=None, prometheus_url: str | None = None) -> None:
        self._core, self._apps, self._api = core, apps, None
        # None: use SNIFFDOG_PROMETHEUS_URL, else the Prometheus found in the cluster. "": no Prometheus (tests).
        self.prometheus_url = prometheus_url
        self._down: tuple[float, ToolProblem] | None = None

    def _clients(self):
        if self._core is None:
            from kubernetes import client

            self._api = kube.api_client()
            self._core, self._apps = client.CoreV1Api(self._api), client.AppsV1Api(self._api)
        return self._core, self._apps

    @_explained
    def get(self, kind: str, namespace: str = "default") -> str:
        core, apps = self._clients()
        kind = kind.lower().rstrip("s")
        lines = []
        if kind == "pod":
            for p in core.list_namespaced_pod(namespace).items:
                st = p.status.container_statuses or []
                restarts = sum(c.restart_count for c in st)
                ready = sum(1 for c in st if c.ready)
                reason = next((c.state.waiting.reason for c in st if c.state and c.state.waiting), p.status.phase)
                lines.append(f"{p.metadata.name}  {ready}/{len(st)}  {reason}  restarts={restarts}  "
                             f"age={_age(p.metadata.creation_timestamp)}")
        elif kind == "deployment":
            for d in apps.list_namespaced_deployment(namespace).items:
                lines.append(f"{d.metadata.name}  ready={d.status.ready_replicas or 0}/{d.spec.replicas}  "
                             f"age={_age(d.metadata.creation_timestamp)}")
        elif kind == "event":
            return self.events(namespace)
        else:
            return f"unsupported kind '{kind}': use pods, deployments or events"
        return _cap("\n".join(lines) or f"no {kind}s in {namespace}")

    @_explained
    def describe(self, kind: str, name: str, namespace: str = "default") -> str:
        core, apps = self._clients()
        kind = kind.lower().rstrip("s")
        if kind == "deployment":
            d = apps.read_namespaced_deployment(name, namespace)
            info = {
                "replicas": {"desired": d.spec.replicas, "ready": d.status.ready_replicas,
                             "available": d.status.available_replicas},
                "selector": d.spec.selector.match_labels,
                "containers": [{"name": c.name, "image": c.image,
                                "resources": {"limits": (c.resources.limits if c.resources else None),
                                              "requests": (c.resources.requests if c.resources else None)}}
                               for c in d.spec.template.spec.containers],
                "conditions": [{"type": c.type, "status": c.status, "reason": c.reason}
                               for c in (d.status.conditions or [])],
            }
        elif kind == "pod":
            p = core.read_namespaced_pod(name, namespace)
            info = {
                "phase": p.status.phase, "node": p.spec.node_name,
                "containers": [{
                    "name": c.name, "ready": c.ready, "restarts": c.restart_count,
                    "state": _state(c.state), "last_state": _state(c.last_state),
                } for c in (p.status.container_statuses or [])],
                "conditions": [{"type": c.type, "status": c.status} for c in (p.status.conditions or [])],
            }
        else:
            return f"unsupported kind '{kind}': use deployment or pod"
        lines = "\n".join(f"- {f}" for f in findings(kind, info))
        return _cap(f"FINDINGS:\n{lines}\n\nDETAIL:\n{json.dumps(info, indent=1, default=str)}")

    @_explained
    def logs(self, pod: str, namespace: str = "default", tail: int = 200, previous: bool = False) -> str:
        core, _ = self._clients()
        raw = core.read_namespaced_pod_log(pod, namespace, tail_lines=min(max(tail, 1), 1000), previous=previous)
        lines = sanitize_log_lines((raw or "").splitlines()[-tail:])
        text, _ = redact("\n".join(lines))
        return _cap(text or "(no log lines)")

    @_explained
    def events(self, namespace: str = "default", name: str | None = None) -> str:
        core, _ = self._clients()
        evs = core.list_namespaced_event(namespace).items
        if name:
            evs = [e for e in evs if e.involved_object and (e.involved_object.name or "").startswith(name)]
        evs.sort(key=lambda e: e.last_timestamp or e.event_time or e.metadata.creation_timestamp
                 or datetime.min.replace(tzinfo=timezone.utc))
        lines = [f"{_age(e.last_timestamp)}  {e.type}  {e.reason}  {e.involved_object.kind}/{e.involved_object.name}: "
                 f"{e.message}" for e in evs[-30:]]
        text, _ = redact("\n".join(sanitize_log_lines(lines)))
        return _cap(text or "no events")

    def _prometheus(self):
        from backend.harness.prometheus import PromEndpoint, find_prometheus

        if self.prometheus_url == "":
            return None
        if self.prometheus_url:
            return PromEndpoint(label=self.prometheus_url, url=self.prometheus_url)
        return find_prometheus(self._api or kube.api_client)

    def promql(self, query: str) -> str:
        endpoint = self._prometheus()
        if endpoint is None:
            raise ToolProblem("No Prometheus is connected, so there are no metrics this session.",
                              "Install one in the cluster (for example kube-prometheus-stack), or set "
                              "SNIFFDOG_PROMETHEUS_URL to yours.", lasting=True)
        try:
            with endpoint.client() as http:
                body = http.get("/api/v1/query", params={"query": query}).json()
        except Exception as exc:  # noqa: BLE001
            raise ToolProblem(f"Prometheus at {endpoint.label} did not answer ({type(exc).__name__}).",
                              "Check that it is running, then try again.") from exc
        if body.get("status") != "success":
            return f"query failed: {str(body.get('error') or body)[:300]}"
        rows = [f"{json.dumps(s.get('metric', {}), sort_keys=True)} = {s['value'][1]}"
                for s in body["data"].get("result", [])[:50]]
        return _cap("\n".join(rows) or "no data")


def findings(kind: str, info: dict) -> list[str]:
    """The few facts that matter, in plain words, ahead of the raw JSON (small models read these first)."""
    out: list[str] = []
    if kind == "pod":
        for c in info.get("containers") or []:
            name, restarts = c.get("name"), c.get("restarts") or 0
            waiting = ((c.get("state") or {}).get("waiting") or {}).get("reason")
            last = (c.get("last_state") or {}).get("terminated") or {}
            if waiting:
                out.append(f"container {name} is in {waiting}")
            if last.get("reason"):
                exit_code = f" (exit {last['exit_code']})" if last.get("exit_code") is not None else ""
                out.append(f"container {name} was {last['reason']}{exit_code} and has restarted {restarts} times")
            elif restarts:
                out.append(f"container {name} has restarted {restarts} times")
            if c.get("ready") is False and not waiting:
                out.append(f"container {name} is not ready")
    elif kind == "deployment":
        r = info.get("replicas") or {}
        if (r.get("ready") or 0) < (r.get("desired") or 0):
            out.append(f"only {r.get('ready') or 0} of {r.get('desired')} replicas are ready")
        for c in info.get("containers") or []:
            if not ((c.get("resources") or {}).get("limits") or {}).get("memory"):
                out.append(f"container {c.get('name')} has no memory limit")
        for cond in info.get("conditions") or []:
            if cond.get("status") == "False":
                out.append(f"condition {cond.get('type')} is False ({cond.get('reason')})")
    return out or ["nothing looks wrong in the spec or status"]


def _state(state) -> dict | None:
    if not state:
        return None
    for k in ("running", "waiting", "terminated"):
        s = getattr(state, k, None)
        if s:
            return {k: {"reason": getattr(s, "reason", None), "exit_code": getattr(s, "exit_code", None),
                        "message": (getattr(s, "message", None) or "")[:200] or None}}
    return None
