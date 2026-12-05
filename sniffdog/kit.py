"""What every Sniffdog command shares: one cluster connection, one Prometheus reader, one way to say what went wrong.

`try`, `brief`, `tune` and `sandbox` all start here, so they connect the same way, read metrics the same way,
report a closed cluster in the same sentence, and parse `ns/name` and `10m` the same way. Tests replace
``KUBE_FACTORY`` and ``METRICS_FACTORY``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, NoReturn, Optional

import typer
from rich.markup import escape


# ── the cluster ──────────────────────────────────────────────────────────────

@dataclass
class Kube:
    """The Kubernetes clients of one context, made once per process."""

    api: Any
    core: Any
    apps: Any
    batch: Any = None
    rbac: Any = None
    net: Any = None
    context: str = ""


def _real_kube(context: Optional[str] = None) -> Kube:
    from kubernetes import client

    from backend.harness import kube

    api = kube.api_client(context)
    return Kube(api, client.CoreV1Api(api), client.AppsV1Api(api), client.BatchV1Api(api),
                client.RbacAuthorizationV1Api(api), client.NetworkingV1Api(api), kube.current_context(context))


KUBE_FACTORY: Callable[[Optional[str]], Kube] = _real_kube
_KUBES: dict[str, Kube] = {}


def kube(context: Optional[str] = None, *, quiet: bool = False) -> Kube:
    """The cluster of the current (or given) context; says what is wrong and exits when it cannot be reached.
    quiet=True raises the failure instead (for the chat agent, whose tools report errors their own way)."""
    key = context or ""
    if key not in _KUBES:
        try:
            _KUBES[key] = KUBE_FACTORY(context)
        except typer.Exit:
            raise
        except Exception as exc:  # noqa: BLE001
            if quiet:
                raise
            fail(exc, context or "")
    return _KUBES[key]


def forget() -> None:
    _KUBES.clear()
    _METRICS.clear()


def console():
    from .cli import console as c

    return c


def fail(exc: BaseException, context: str = "", code: int = 1) -> NoReturn:
    """One sentence about what is wrong and one about what to do, whatever the cause, then exit."""
    from backend.harness import kube as k

    if isinstance(exc, typer.Exit):
        raise exc
    text = getattr(exc, "sentence", None)
    if text is None and isinstance(exc, (ValueError, RuntimeError)) and getattr(exc, "status", None) is None \
            and type(exc).__name__ not in ("ConfigException", "ApiException", "MaxRetryError"):
        text = str(exc)
    if text is None:
        problem, fix = k.explain(exc, context=context or k.current_context())
        text = f"{problem} {fix}"
    console().print(f"[red]error:[/] {escape(text)}")
    raise typer.Exit(code)


def say_error(text: str, code: int = 1) -> NoReturn:
    console().print(f"[red]error:[/] {text}")
    raise typer.Exit(code)


def guarded(fn: Callable[[], Any], context: str = "") -> Any:
    """Run a cluster read; a failure becomes the one-sentence error."""
    try:
        return fn()
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        fail(exc, context)


def target(text: str, namespace: Optional[str] = None, context: Optional[str] = None) -> tuple[str, str]:
    """`shop/checkout` or `checkout` (+ --namespace, else the context's namespace) → (namespace, name)."""
    ns, _, name = (text or "").strip().rpartition("/")
    if not name:
        say_error("say which workload: <namespace>/<deployment>, e.g. shop/checkout", 2)
    from backend.harness.undo import default_namespace

    return ns or namespace or default_namespace(context), name


def duration(text: str, low: int, high: int) -> int:
    """`90s`, `10m`, `2h`, `7d` → seconds within [low, high], or a usage error with the sentence."""
    from backend.harness.undo import parse_duration

    try:
        return parse_duration(text, low=low, high=high)
    except ValueError as e:
        say_error(escape(str(e)), 2)


def person(action: str) -> None:
    from .cli import _require_person

    _require_person(action)


# ── metrics ──────────────────────────────────────────────────────────────────

class Metrics:
    """Prometheus, read synchronously: Sniffdog's named metrics per workload, and raw PromQL."""

    def __init__(self, endpoint) -> None:
        self.endpoint, self.label = endpoint, endpoint.label
        self._source = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def read(self, entity: str, metric: str) -> float | None:
        """A named metric (p99_latency, error_rate, memory_usage...) for `k8s/<ns>/<deployment>`; None = no data."""
        if self._source is None:
            self._source, self._loop = self.endpoint.source(), asyncio.new_event_loop()
        try:
            return self._loop.run_until_complete(asyncio.wait_for(self._source.read(entity, metric), 8))
        except Exception:  # noqa: BLE001 - a missing reading is no reading
            return None

    __call__ = read  # the measuring loops take a read(entity, metric) function

    def query(self, promql: str, at: float | None = None) -> list[dict]:
        try:
            with self.endpoint.client() as http:
                params = {"query": promql, **({"time": f"{at:.0f}"} if at else {})}
                body = http.get("/api/v1/query", params=params).json()
            return ((body.get("data") or {}).get("result") or []) if body.get("status") == "success" else []
        except Exception:  # noqa: BLE001
            return []

    def range(self, promql: str, start: float, end: float, step: float) -> list[float | None]:
        """One series on a regular grid from start to end; gaps are None."""
        try:
            with self.endpoint.client() as http:
                body = http.get("/api/v1/query_range", params={"query": promql, "start": f"{start:.0f}",
                                                              "end": f"{end:.0f}", "step": f"{step:.0f}"}).json()
            result = (body.get("data") or {}).get("result") or []
            if body.get("status") != "success" or not result:
                return []
            points = {round(float(t)): float(v) for t, v in result[0].get("values") or []}
        except Exception:  # noqa: BLE001
            return []
        out, t = [], start
        while t <= end + 1:
            v = points.get(round(t))
            out.append(v if v is not None and v == v else None)
            t += step
        return out

    def range_all(self, promql: str, start: float, end: float, step: float, timeout: float = 60) -> list[tuple[dict, list]]:
        """Every series of a range query on a regular grid from start to end: [(labels, values)], gaps None."""
        try:
            with self.endpoint.client(timeout=timeout) as http:
                body = http.get("/api/v1/query_range", params={"query": promql, "start": f"{start:.0f}",
                                                              "end": f"{end:.0f}", "step": f"{step:.0f}"}).json()
        except Exception:  # noqa: BLE001
            return []
        if body.get("status") != "success":
            return []
        n = int(round((end - start) / step)) + 1
        out = []
        for r in (body.get("data") or {}).get("result") or []:
            vals: list = [None] * n
            for t, v in r.get("values") or []:
                i = int(round((float(t) - start) / step))
                if 0 <= i < n:
                    f = float(v)
                    vals[i] = f if f == f and f not in (float("inf"), float("-inf")) else None
            out.append((r.get("metric") or {}, vals))
        return out

    def close(self) -> None:
        if self._source is not None and self._loop is not None:
            with contextlib.suppress(Exception):
                self._loop.run_until_complete(self._source.aclose())
            self._loop.close()
            self._source = self._loop = None


def _real_metrics(k: Kube | None) -> Optional[Metrics]:
    from backend.harness.prometheus import find_prometheus

    try:
        endpoint = find_prometheus(k.api if k is not None else None)
    except Exception:  # noqa: BLE001
        return None
    return Metrics(endpoint) if endpoint is not None else None


METRICS_FACTORY: Callable[[Optional[Kube]], Optional[Metrics]] = _real_metrics
_METRICS: dict[str, Optional[Metrics]] = {}


def metrics(k: Kube | None = None) -> Optional[Metrics]:
    """The Prometheus for this cluster (configured, or found in it), or None. SNIFFDOG_PROMETHEUS=off skips it."""
    if os.getenv("SNIFFDOG_PROMETHEUS", "").strip().lower() in ("off", "0", "no", "false"):
        return None
    key = k.context if k is not None else ""
    if key not in _METRICS:
        _METRICS[key] = METRICS_FACTORY(k)
    return _METRICS[key]


# ── time, said the same way everywhere ───────────────────────────────────────

def ago(ts: float | None, now: float | None = None) -> str:
    if not ts:
        return "-"
    d = max(0, (now or time.time()) - ts)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= n:
            return f"{int(d // n)}{unit} ago"
    return "just now"


def clock(ts: float | None, now: float | None = None) -> str:
    """`14:32` today, `Tue 14:32` within a week, `Nov 21 14:32` before that (local time)."""
    if not ts:
        return "?"
    d = (now or time.time()) - ts
    fmt = "%H:%M" if d < 20 * 3600 else ("%a %H:%M" if d < 6 * 86400 else "%b %d %H:%M")
    return time.strftime(fmt, time.localtime(ts))
