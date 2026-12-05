"""Live telemetry from Prometheus, so contracts are judged on the metrics SREs already trust.

Entities that come from Kubernetes alerts are addressed as ``k8s/<namespace>/<deployment>``.
Each Sniffdog metric name maps to a PromQL template; ``$namespace`` and ``$deployment`` are
substituted (label-escaped) before querying. The defaults target what kube-prometheus-stack
ships (cAdvisor + kube-state-metrics + kubelet) plus the common ``http_requests_total`` /
``http_request_duration_seconds`` conventions; override or extend them per installation with
a JSON file (``SNIFFDOG_PROM_QUERIES``).

Nobody should have to port-forward or paste a URL to be measured: when no URL is configured,
``find_prometheus`` looks for the Prometheus service in the cluster and reads it through the API
server's service proxy with the kubeconfig's own credentials.

Semantics match ``StoreMetricSource``: no result, NaN, or a sample older than ``max_age``
is *no data* (``None``), never a stable value, so a broken scrape cannot "confirm" a fix.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

import httpx

logger = logging.getLogger(__name__)

K8S_PREFIX = "k8s/"

_POD = 'namespace="$namespace",pod=~"$deployment-[a-z0-9]+-[a-z0-9]+"'
_CTR = _POD + ',container!="",container!="POD"'

DEFAULT_QUERIES: dict[str, str] = {
    # memory as % of the limit: the number OOM fixes are judged on
    "memory_usage": (f"100 * sum(container_memory_working_set_bytes{{{_CTR}}})"
                     f" / sum(kube_pod_container_resource_limits{{{_POD},resource=\"memory\"}})"),
    "memory_working_set": f"sum(container_memory_working_set_bytes{{{_CTR}}}) / 1048576",
    "cpu_usage": (f"100 * sum(rate(container_cpu_usage_seconds_total{{{_CTR}}}[2m]))"
                  f" / sum(kube_pod_container_resource_limits{{{_POD},resource=\"cpu\"}})"),
    "cpu_throttled_pct": (f"100 * sum(rate(container_cpu_cfs_throttled_periods_total{{{_CTR}}}[5m]))"
                          f" / sum(rate(container_cpu_cfs_periods_total{{{_CTR}}}[5m]))"),
    "restart_count": f"sum(increase(kube_pod_container_status_restarts_total{{{_POD}}}[10m]))",
    "readiness_failures": f"sum(1 - kube_pod_status_ready{{{_POD},condition=\"true\"}})",
    "available_replicas": 'kube_deployment_status_replicas_available{namespace="$namespace",deployment="$deployment"}',
    "error_rate": (f"100 * sum(rate(http_requests_total{{{_POD},code=~\"5..\"}}[2m]))"
                   f" / sum(rate(http_requests_total{{{_POD}}}[2m]))"),
    "requests_per_second": f"sum(rate(http_requests_total{{{_POD}}}[2m]))",
    "p99_latency": (f"1000 * histogram_quantile(0.99, sum by (le) "
                    f"(rate(http_request_duration_seconds_bucket{{{_POD}}}[2m])))"),
}


def k8s_entity_id(namespace: str, deployment: str) -> str:
    return f"{K8S_PREFIX}{namespace}/{deployment}"


def parse_k8s_entity(entity_id: str) -> tuple[str, str] | None:
    if not entity_id.startswith(K8S_PREFIX):
        return None
    parts = entity_id[len(K8S_PREFIX):].split("/")
    return (parts[0], parts[1]) if len(parts) == 2 and all(parts) else None


def _label_value(v: str) -> str:
    # PromQL string literal escaping; regex metacharacters are irrelevant for DNS-1123 names,
    # which is all parse_k8s_entity ever yields from validated alerts.
    return v.replace("\\", "\\\\").replace('"', '\\"')


def load_queries(path: str | None = None) -> dict[str, str]:
    queries = dict(DEFAULT_QUERIES)
    path = path or os.getenv("SNIFFDOG_PROM_QUERIES")
    if path:
        with open(path, encoding="utf-8") as f:
            queries.update({str(k): str(v) for k, v in json.load(f).items()})
    return queries


class PrometheusMetricSource:
    """``MetricSource`` over the Prometheus HTTP API (instant queries)."""

    def __init__(
        self,
        url: str,
        *,
        queries: Mapping[str, str] | None = None,
        max_age_seconds: float = 120.0,
        timeout: float = 10.0,
        headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._queries = dict(queries or DEFAULT_QUERIES)
        self._max_age = max_age_seconds
        self._client_args = dict(base_url=url.rstrip("/"), timeout=timeout,
                                 headers=dict(headers or {}), transport=transport)
        self._client = httpx.AsyncClient(**self._client_args)

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client.is_closed:  # the harness may be restarted after aclose()
            self._client = httpx.AsyncClient(**self._client_args)
        return self._client

    @classmethod
    def from_env(cls) -> "PrometheusMetricSource | None":
        url = os.getenv("SNIFFDOG_PROMETHEUS_URL") or os.getenv("PII_PROMETHEUS_URL")  # same one the streamer reads
        if not url:
            return None
        token = os.getenv("SNIFFDOG_PROMETHEUS_TOKEN")
        return cls(url, queries=load_queries(), headers={"Authorization": f"Bearer {token}"} if token else None)

    def query_for(self, entity_id: str, metric: str) -> str | None:
        target = parse_k8s_entity(entity_id)
        template = self._queries.get(metric)
        if not target or not template:
            return None
        ns, dep = (_label_value(x) for x in target)
        return template.replace("$namespace", ns).replace("$deployment", dep)

    async def read(self, entity_id: str, metric: str) -> float | None:
        q = self.query_for(entity_id, metric)
        if q is None:
            return None
        try:
            r = await self.client.get("/api/v1/query", params={"query": q})
            r.raise_for_status()
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            logger.warning("prometheus query failed for %s/%s: %s", entity_id, metric, e)
            return None
        if body.get("status") != "success":
            return None
        result = (body.get("data") or {}).get("result") or []
        if len(result) != 1:  # empty = no data; several series = the template is ambiguous
            if len(result) > 1:
                logger.warning("prometheus returned %d series for %s; aggregate the template", len(result), metric)
            return None
        ts, raw = result[0]["value"]
        value = float(raw)
        if math.isnan(value) or math.isinf(value) or time.time() - float(ts) > self._max_age:
            return None
        return value

    async def alist_metrics(self, entity_id: str) -> list[str] | None:
        """Metrics that currently return data for the entity: the model may only use these."""
        if not parse_k8s_entity(entity_id):
            return None
        found = []
        for metric in self._queries:
            if await self.read(entity_id, metric) is not None:
                found.append(metric)
        return found

    async def aclose(self) -> None:
        await self._client.aclose()


class RoutingMetricSource:
    """Kubernetes entities read from Prometheus; everything else from the fallback source."""

    def __init__(self, prometheus: PrometheusMetricSource, fallback) -> None:
        self.prometheus = prometheus
        self.fallback = fallback

    async def read(self, entity_id: str, metric: str) -> float | None:
        if parse_k8s_entity(entity_id):
            return await self.prometheus.read(entity_id, metric)
        return await self.fallback.read(entity_id, metric)

    async def alist_metrics(self, entity_id: str) -> list[str] | None:
        if parse_k8s_entity(entity_id):
            return await self.prometheus.alist_metrics(entity_id)
        lister = getattr(self.fallback, "list_metrics", None)
        return lister(entity_id) if lister else None

    async def aclose(self) -> None:
        await self.prometheus.aclose()


# ── finding Prometheus without being told where it is ────────────────────────

@dataclass(frozen=True)
class PromService:
    namespace: str
    name: str
    port: int | str

    @property
    def proxy_path(self) -> str:
        return f"/api/v1/namespaces/{self.namespace}/services/{self.name}:{self.port}/proxy"


class KubeProxyTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """HTTP to a service inside the cluster, carried by the Kubernetes client through the API server's
    service proxy: the kubeconfig's certificates, tokens and login helpers apply, and nothing needs a
    port-forward or an ingress."""

    def __init__(self, api, service: PromService, timeout: float = 10.0) -> None:
        self.api, self.service, self.timeout = api, service, timeout

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        from . import kube

        try:
            status, data = kube.request(self.api, request.method, self.service.proxy_path + request.url.path,
                                        params=list(request.url.params.multi_items()), timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 - the cluster did not answer at all
            raise httpx.ConnectError(str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__,
                                     request=request) from exc
        return httpx.Response(status, content=data, request=request)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await asyncio.to_thread(self.handle_request, request)


@dataclass
class PromEndpoint:
    """Where Prometheus is, and a way to read it: a URL someone configured, or a service found in the cluster."""

    label: str  # shown to people
    url: str = ""
    service: PromService | None = None
    api: Any = None
    headers: dict = field(default_factory=dict)

    def _args(self, timeout: float) -> dict:
        if self.service is not None:
            return {"base_url": "http://prometheus.in-cluster",
                    "transport": KubeProxyTransport(self.api, self.service, timeout=timeout), "timeout": timeout}
        return {"base_url": self.url.rstrip("/"), "headers": self.headers, "timeout": timeout}

    def client(self, timeout: float = 15.0) -> httpx.Client:
        return httpx.Client(**self._args(timeout))

    def source(self) -> PrometheusMetricSource:
        args = self._args(10.0)
        return PrometheusMetricSource(args["base_url"], queries=load_queries(), headers=args.get("headers"),
                                      transport=args.get("transport"))


_NOT_PROMETHEUS = ("operator", "exporter", "alertmanager", "kube-state-metrics", "pushgateway", "adapter",
                   "blackbox", "grafana", "thanos", "reloader", "webhook")
_PORT_NAMES = ("http-web", "web", "http", "prometheus")
_USUAL_NAMESPACES = ("monitoring", "prometheus", "observability", "kube-prometheus-stack", "kube-system", "default")


def rank_services(items: list[dict]) -> list[PromService]:
    """Services that look like a Prometheus server, most likely first (Service objects as the API returns them)."""
    scored = []
    for item in items:
        meta, spec = item.get("metadata") or {}, item.get("spec") or {}
        name, ns, labels = meta.get("name") or "", meta.get("namespace") or "", meta.get("labels") or {}
        low = name.lower()
        labelled = "prometheus" in (labels.get("app.kubernetes.io/name"), labels.get("app"))
        if not ("prometheus" in low or labelled) or any(word in low for word in _NOT_PROMETHEUS):
            continue
        ports = spec.get("ports") or []
        port = (next((p["port"] for want in _PORT_NAMES for p in ports if p.get("name") == want), None)
                or next((p["port"] for want in (9090, 80) for p in ports if p.get("port") == want), None)
                or (ports[0].get("port") if ports else None))
        if port is None:
            continue
        score = (4 * labelled + 2 * (spec.get("clusterIP") not in (None, "", "None"))
                 + 2 * (low in ("prometheus", "prometheus-server", "prometheus-k8s") or low.endswith("-prometheus"))
                 + (ns in _USUAL_NAMESPACES[:4]))
        scored.append((-score, ns, name, PromService(ns, name, port)))
    return [service for *_, service in sorted(scored, key=lambda row: row[:3])]


def _answers(api, service: PromService, timeout: float) -> bool:
    try:
        with httpx.Client(base_url="http://prometheus.in-cluster", timeout=timeout,
                          transport=KubeProxyTransport(api, service, timeout=timeout)) as http:
            r = http.get("/api/v1/query", params={"query": "vector(1)"})
            return r.status_code == 200 and r.json().get("status") == "success"
    except (httpx.HTTPError, ValueError):
        return False


def discover_prometheus(api, timeout: float = 4.0, max_probes: int = 5) -> PromService | None:
    """The cluster's Prometheus service, checked by asking it a question; ``None`` when there isn't one."""
    from . import kube

    try:
        items = kube.get_json(api, "/api/v1/services", timeout).get("items") or []
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) != 403:
            raise
        items = []  # not allowed to list every namespace: look where Prometheus usually lives
        for ns in _USUAL_NAMESPACES:
            try:
                items += kube.get_json(api, f"/api/v1/namespaces/{ns}/services", timeout).get("items") or []
            except Exception as inner:  # noqa: BLE001
                if getattr(inner, "status", None) not in (403, 404):
                    raise
    for service in rank_services(items)[:max_probes]:
        if _answers(api, service, timeout):
            return service
    return None


_FOUND: dict[tuple[str, str], tuple[float, PromEndpoint | None]] = {}


def forget_prometheus() -> None:
    _FOUND.clear()


def find_prometheus(api=None) -> PromEndpoint | None:
    """Prometheus for this session: the configured URL if there is one, else the one in the cluster.

    ``api`` is a Kubernetes ``ApiClient`` or a function that makes one (default: the current context).
    The search runs once per cluster; a cluster without Prometheus is asked again after two minutes."""
    url = os.getenv("SNIFFDOG_PROMETHEUS_URL") or os.getenv("PII_PROMETHEUS_URL")
    if url:
        token = os.getenv("SNIFFDOG_PROMETHEUS_TOKEN")
        return PromEndpoint(label=url, url=url, headers={"Authorization": f"Bearer {token}"} if token else {})
    from . import kube

    key = (os.getenv("KUBECONFIG", ""), kube.current_context())
    hit = _FOUND.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        client = api() if callable(api) else (api or kube.api_client())
        service = discover_prometheus(client)
    except Exception as exc:  # noqa: BLE001 - no cluster, no Prometheus: the caller says what that means
        logger.info("could not look for Prometheus in the cluster: %s", str(exc).splitlines()[0][:200])
        return None
    found = PromEndpoint(label=f"{service.namespace}/{service.name} (found in the cluster)", service=service,
                         api=client) if service else None
    _FOUND[key] = (time.monotonic() + (3600 if found else 120), found)
    return found
