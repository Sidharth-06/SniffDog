"""Replaying a case: a cluster that answers every read from what the case recorded, and never the real one.

A read the original investigation made gets the same answer it got then. A read it never made gets the closest
recorded answer of the same tool when there is one (the same kind of object, say), and otherwise a plain "not
recorded", which is itself useful to the agent: that evidence was not there to be had.
"""

from __future__ import annotations

import json

from .cases import Case

NOT_RECORDED = "(not recorded: this read was not made during the incident, so its answer is unknown)"

_FIELDS = {"k8s_get": ("kind", "namespace"), "k8s_describe": ("kind", "name", "namespace"),
           "k8s_logs": ("pod", "namespace", "previous"), "k8s_events": ("namespace", "name"),
           "promql_query": ("query",), "what_died": ("namespace",), "what_changed": ("namespace",)}


def _norm(tool: str, args: dict) -> tuple:
    keep = _FIELDS.get(tool, ())
    out = []
    for k in keep:
        v = (args or {}).get(k)
        if k == "kind" and isinstance(v, str):
            v = v.lower().rstrip("s")
        out.append(json.dumps(v, sort_keys=True, default=str))
    return (tool, *out)


class ReplayCluster:
    """The cluster side of Session, answering from a recording. `seen` lists every answer given."""

    def __init__(self, case: Case) -> None:
        self.exact: dict[tuple, str] = {}
        self.by_tool: dict[str, list[tuple[dict, str]]] = {}
        for s in case.steps:
            if s.tool in _FIELDS:
                self.exact.setdefault(_norm(s.tool, s.args), s.result)
                self.by_tool.setdefault(s.tool, []).append((s.args or {}, s.result))
        self.seen: list[str] = []

    def _answer(self, tool: str, args: dict) -> str:
        text = self.exact.get(_norm(tool, args))
        if text is None:
            recorded = self.by_tool.get(tool) or []
            kind = str((args or {}).get("kind", "")).lower().rstrip("s")
            same = [r for a, r in recorded if str(a.get("kind", "")).lower().rstrip("s") == kind] if kind else []
            text = (same or [r for _, r in recorded] or [NOT_RECORDED])[0]
        self.seen.append(text)
        return text

    def get(self, kind: str, namespace: str = "default") -> str:
        return self._answer("k8s_get", {"kind": kind, "namespace": namespace})

    def describe(self, kind: str, name: str, namespace: str = "default") -> str:
        return self._answer("k8s_describe", {"kind": kind, "name": name, "namespace": namespace})

    def logs(self, pod: str, namespace: str = "default", tail: int = 200, previous: bool = False) -> str:
        return self._answer("k8s_logs", {"pod": pod, "namespace": namespace, "previous": previous})

    def events(self, namespace: str = "default", name: str | None = None) -> str:
        return self._answer("k8s_events", {"namespace": namespace, "name": name or ""})

    def promql(self, query: str) -> str:
        return self._answer("promql_query", {"query": query})

    def what_died(self, hours: float = 24, namespace: str = "") -> str:
        return self._answer("what_died", {"namespace": namespace})

    def what_changed(self, hours: float = 12, namespace: str = "") -> str:
        return self._answer("what_changed", {"namespace": namespace})
