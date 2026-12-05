"""Sniffdog finds the cluster and its Prometheus by itself, and says what is wrong in plain words when it can't.

These run the real Kubernetes client against a small stand-in for the API server on localhost.
"""

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from backend.harness import kube
from backend.harness.prometheus import (
    PromService,
    find_prometheus,
    forget_prometheus,
    k8s_entity_id,
    rank_services,
)

KUBECONFIG = """\
apiVersion: v1
kind: Config
current-context: staging
clusters: [{{name: c, cluster: {{server: "{server}"}}}}]
users: [{{name: u, user: {{token: t0k}}}}]
contexts: [{{name: staging, context: {{cluster: c, user: u}}}}]
"""


def svc(namespace, name, *ports, labels=None, headless=False):
    return {"metadata": {"namespace": namespace, "name": name, "labels": labels or {}},
            "spec": {"clusterIP": "None" if headless else "10.0.0.9",
                     "ports": [{"name": n, "port": p} for n, p in ports]}}


def vector(value):
    return {"status": "success", "data": {"resultType": "vector", "result": [{"metric": {}, "value": [time.time(), str(value)]}]}}


class FakeApiServer:
    """Answers the few paths these tests need; `routes` maps a path to (status, body) or to a callable(query)."""

    def __init__(self, routes, posts=None):
        self.routes, self.posts, self.seen = routes, posts or {}, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = urlparse(self.path).path.rstrip("/")
                status, body = outer.posts.get(path, (404, {"kind": "Status", "code": 404, "message": "not found"}))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                url = urlparse(self.path)
                path = url.path.rstrip("/") or "/"  # the client asks for /version/
                outer.seen.append((path, parse_qs(url.query), self.headers.get("Authorization")))
                answer = outer.routes.get(path, (404, {"kind": "Status", "code": 404, "message": "not found"}))
                status, body = answer(parse_qs(url.query)) if callable(answer) else answer
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    """A kubeconfig whose current context points at a fake API server; yields a function that sets its routes."""
    servers = []

    def start(routes, posts=None):
        server = FakeApiServer({"/version": (200, {"gitVersion": "v1.31.2"}), **routes}, posts)
        servers.append(server)
        path = tmp_path / "kubeconfig"
        path.write_text(KUBECONFIG.format(server=server.url), encoding="utf-8")
        monkeypatch.setenv("KUBECONFIG", str(path))
        return server

    for name in ("SNIFFDOG_PROMETHEUS_URL", "PII_PROMETHEUS_URL", "SNIFFDOG_KUBE_CONTEXT", "KUBERNETES_SERVICE_HOST"):
        monkeypatch.delenv(name, raising=False)
    forget_prometheus()
    yield start
    for s in servers:
        s.close()
    forget_prometheus()


STACK = [
    svc("monitoring", "kps-operator", ("https", 443), labels={"app": "kube-prometheus-stack-operator"}),
    svc("monitoring", "kps-prometheus-node-exporter", ("http-metrics", 9100)),
    svc("monitoring", "alertmanager-operated", ("http-web", 9093), headless=True),
    svc("monitoring", "prometheus-operated", ("http-web", 9090), headless=True),
    svc("monitoring", "kps-kube-prometheus-prometheus", ("http-web", 9090), ("reloader-web", 8080),
        labels={"app.kubernetes.io/name": "prometheus"}),
    svc("shop", "checkout", ("http", 80)),
]
PROXY = "/api/v1/namespaces/monitoring/services/kps-kube-prometheus-prometheus:9090/proxy/api/v1/query"


# ── the cluster ──────────────────────────────────────────────────────────────

def test_a_reachable_cluster_reports_its_context_and_version(cluster):
    cluster({})
    status = kube.cluster_status()
    assert status.ok and status.context == "staging" and status.version == "v1.31.2" and not status.problem


def test_no_kubeconfig_is_explained_with_the_next_step(tmp_path, monkeypatch):
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "missing"))
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    status = kube.cluster_status()
    assert not status.ok
    assert "kubeconfig" in status.problem.lower() and "ConfigException" not in status.problem
    assert "kubectl" in status.fix


def test_an_unreachable_cluster_names_the_context_and_fails_fast(tmp_path, monkeypatch):
    path = tmp_path / "kubeconfig"
    path.write_text(KUBECONFIG.format(server="http://127.0.0.1:9"), encoding="utf-8")  # nothing listens on port 9
    monkeypatch.setenv("KUBECONFIG", str(path))
    t = time.monotonic()
    status = kube.cluster_status(timeout=2)
    assert time.monotonic() - t < 8
    assert not status.ok and status.context == "staging"
    assert "reach" in status.problem and "staging" in status.problem and "Traceback" not in status.problem


def test_rejected_credentials_and_missing_permissions_read_differently(cluster):
    cluster({"/version": (401, {"kind": "Status", "code": 401, "message": "Unauthorized"})})
    denied = kube.cluster_status()
    assert not denied.ok and "credentials" in denied.problem and "log in" in denied.fix.lower()
    problem, fix = kube.explain(kube.api_error(403, "pods is forbidden"), context="staging")
    assert "permission" in problem and "staging" in problem


def test_calls_time_out_instead_of_hanging(cluster):
    def slow(query):
        time.sleep(3)
        return 200, {"items": []}

    cluster({"/api/v1/namespaces/shop/pods": slow})
    from kubernetes import client

    core = client.CoreV1Api(kube.api_client(timeout=0.5))
    t = time.monotonic()
    with pytest.raises(Exception):
        core.list_namespaced_pod("shop")
    assert time.monotonic() - t < 2.5


# ── Prometheus, found in the cluster ─────────────────────────────────────────

def test_the_real_prometheus_service_is_ranked_ahead_of_its_neighbours():
    ranked = rank_services(STACK)
    assert ranked[0] == PromService("monitoring", "kps-kube-prometheus-prometheus", 9090)
    assert PromService("monitoring", "prometheus-operated", 9090) in ranked
    names = [s.name for s in ranked]
    assert "kps-operator" not in names and "kps-prometheus-node-exporter" not in names
    assert "alertmanager-operated" not in names and "checkout" not in names
    assert rank_services([svc("prometheus", "prometheus-server", ("http", 80))])[0].port == 80


def test_prometheus_is_found_in_the_cluster_and_read_through_the_api_server(cluster):
    server = cluster({"/api/v1/services": (200, {"items": STACK}), PROXY: (200, vector(87.5))})
    found = find_prometheus(kube.api_client)
    assert found is not None and found.service == PromService("monitoring", "kps-kube-prometheus-prometheus", 9090)
    assert "monitoring/kps-kube-prometheus-prometheus" in found.label and "found in the cluster" in found.label
    value = asyncio.run(found.source().read(k8s_entity_id("shop", "checkout"), "memory_usage"))
    assert value == 87.5
    path, query, auth = server.seen[-1]
    assert path == PROXY and 'namespace="shop"' in query["query"][0]
    assert auth == "Bearer t0k"  # the kubeconfig's credentials, no port-forward and no second login
    with found.client() as http:  # the same door for the agent's own PromQL
        assert http.get("/api/v1/query", params={"query": "up"}).json()["status"] == "success"


def test_a_service_that_does_not_answer_like_prometheus_is_passed_over(cluster):
    operated = "/api/v1/namespaces/monitoring/services/prometheus-operated:9090/proxy/api/v1/query"
    cluster({"/api/v1/services": (200, {"items": STACK}),
             PROXY: (503, {"kind": "Status", "code": 503, "message": "no endpoints available"}),
             operated: (200, vector(1))})
    assert find_prometheus(kube.api_client).service.name == "prometheus-operated"


def test_no_prometheus_in_the_cluster_is_an_answer_not_an_error(cluster):
    cluster({"/api/v1/services": (200, {"items": [svc("shop", "checkout", ("http", 80))]})})
    assert find_prometheus(kube.api_client) is None


def test_without_permission_to_list_every_namespace_the_usual_ones_are_tried(cluster):
    forbidden = (403, {"kind": "Status", "code": 403, "message": "services is forbidden"})
    cluster({"/api/v1/services": forbidden,
             "/api/v1/namespaces/monitoring/services": (200, {"items": STACK}),
             PROXY: (200, vector(1))})
    assert find_prometheus(kube.api_client).service.namespace == "monitoring"


def test_a_configured_url_wins_and_the_cluster_is_not_searched(cluster, monkeypatch):
    server = cluster({"/api/v1/services": (200, {"items": STACK})})
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", "http://prom.internal:9090")
    found = find_prometheus(kube.api_client)
    assert found.url == "http://prom.internal:9090" and found.service is None and "prom.internal" in found.label
    assert not any(path == "/api/v1/services" for path, _, _ in server.seen)


def test_the_search_is_done_once_per_cluster_not_on_every_call(cluster):
    server = cluster({"/api/v1/services": (200, {"items": STACK}), PROXY: (200, vector(1))})
    for _ in range(3):
        assert find_prometheus(kube.api_client) is not None
    assert sum(path == "/api/v1/services" for path, _, _ in server.seen) == 1


def test_an_unreachable_cluster_means_no_prometheus_rather_than_a_crash(tmp_path, monkeypatch):
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "missing"))
    monkeypatch.delenv("SNIFFDOG_PROMETHEUS_URL", raising=False)
    monkeypatch.delenv("PII_PROMETHEUS_URL", raising=False)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    forget_prometheus()
    assert find_prometheus(kube.api_client) is None


# ── wired in: the local harness and the commands people run ──────────────────

def test_the_local_harness_measures_with_the_prometheus_it_found(cluster, tmp_path, monkeypatch):
    from backend.harness import FixMemory
    from backend.harness.local import build_local_harness

    monkeypatch.delenv("SNIFFDOG_HARNESS_EXECUTOR", raising=False)
    cluster({"/api/v1/services": (200, {"items": STACK}), PROXY: (200, vector(42))})
    h = build_local_harness(FixMemory(tmp_path / "m.sqlite3"), str(tmp_path / "c.sqlite3"))
    assert h.executor is not None and h.cluster.ok and h.cluster.context == "staging"
    assert "found in the cluster" in h.metrics_label
    assert asyncio.run(h.metrics.read(k8s_entity_id("shop", "checkout"), "memory_usage")) == 42


def test_submitting_a_fix_with_no_cluster_says_so_instead_of_blaming_the_metrics(tmp_path, monkeypatch):
    import sniffdog.backends as b

    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "missing"))
    for name in ("SNIFFDOG_HARNESS_EXECUTOR", "SNIFFDOG_PROMETHEUS_URL", "PII_PROMETHEUS_URL",
                 "KUBERNETES_SERVICE_HOST", "SNIFFDOG_SERVER_URL", "SNIFFDOG_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setattr(b, "CREDENTIALS", tmp_path / "home" / "credentials.json")
    forget_prometheus()
    backend = b.LocalBackend(str(tmp_path / "m.sqlite3"), str(tmp_path / "c.sqlite3"), handle="alice")
    backend.create_agent("claude")
    fix = {"workload": {"namespace": "shop", "deployment": "checkout"},
           "change": [{"container": "app", "env": {"POOL": "20"}}]}
    with pytest.raises(b.CLIError) as err:
        backend.referee_submit(fix, "claude")
    assert "No kubeconfig found" in str(err.value) and "kubectl" in str(err.value)
    assert backend.referee_scorecard() == {}  # an unreachable cluster is not a mark against the agent


def test_a_cluster_that_is_down_is_not_waited_for_again_seconds_later(tmp_path, monkeypatch):
    """Inside one session, several commands ask "is there a cluster?". The second one must not pay the timeout."""
    path = tmp_path / "kubeconfig"
    path.write_text(KUBECONFIG.format(server="http://127.0.0.1:9"), encoding="utf-8")
    monkeypatch.setenv("KUBECONFIG", str(path))
    first = kube.cluster_status(timeout=2)
    t = time.monotonic()
    again = kube.cluster_status(timeout=2, fresh=False)
    assert time.monotonic() - t < 0.5 and again == first and not again.ok


def test_plain_requests_carry_the_kubeconfig_credentials_and_report_error_statuses(cluster):
    server = cluster({"/api/v1/namespaces/shop/pods": (200, {"items": []}),
                      "/api/v1/namespaces/secret/pods": (403, {"kind": "Status", "code": 403, "message": "forbidden"})})
    api = kube.api_client()
    assert kube.get_json(api, "/api/v1/namespaces/shop/pods", params=[("limit", "5")]) == {"items": []}
    path, query, auth = server.seen[-1]
    assert path == "/api/v1/namespaces/shop/pods" and query == {"limit": ["5"]} and auth == "Bearer t0k"
    with pytest.raises(kube.ApiError) as err:
        kube.get_json(api, "/api/v1/namespaces/secret/pods")
    assert err.value.status == 403 and "permission" in kube.explain(err.value, context="staging")[0]


def test_cluster_id_uses_kube_system_uid(monkeypatch):
    import hashlib
    from types import SimpleNamespace

    from backend.harness import kube

    monkeypatch.setattr(kube, "_CLUSTER_IDS", {})
    monkeypatch.setattr(kube, "current_context", lambda context=None: "prod")
    monkeypatch.setattr(kube, "api_client", lambda *a, **k: SimpleNamespace(configuration=SimpleNamespace(host="https://k")))
    monkeypatch.setattr(kube, "get_json", lambda api, path, timeout=None: {"metadata": {"uid": "uid-123"}})
    assert kube.cluster_id() == hashlib.sha256(b"uid-123").hexdigest()[:16]
    assert kube.cluster_label() == "prod"


def test_cluster_id_falls_back_to_server(monkeypatch):
    import hashlib
    from types import SimpleNamespace

    from backend.harness import kube

    def refuse(*a, **k):
        raise PermissionError("forbidden")

    monkeypatch.setattr(kube, "_CLUSTER_IDS", {})
    monkeypatch.setattr(kube, "current_context", lambda context=None: "dev")
    monkeypatch.setattr(kube, "api_client", lambda *a, **k: SimpleNamespace(configuration=SimpleNamespace(host="https://k8s")))
    monkeypatch.setattr(kube, "get_json", refuse)
    assert kube.cluster_id() == hashlib.sha256(b"server:https://k8s").hexdigest()[:16]


def test_cluster_id_is_the_same_for_every_user_of_one_cluster(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from backend.harness import kube

    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nCLUSTER-CA\n-----END CERTIFICATE-----\n")
    monkeypatch.setattr(kube, "current_context", lambda context=None: context or "admin")

    def run(host, can_read_kube_system):
        monkeypatch.setattr(kube, "_CLUSTER_IDS", {})
        monkeypatch.setattr(kube, "api_client", lambda *a, **k: SimpleNamespace(
            configuration=SimpleNamespace(host=host, ssl_ca_cert=str(ca))))

        def get_json(api, path, timeout=None):
            if not can_read_kube_system:
                raise PermissionError("forbidden")
            return {"metadata": {"uid": "uid-123"}}

        monkeypatch.setattr(kube, "get_json", get_json)
        return kube.cluster_id()

    assert run("https://10.0.0.1", True) == run("https://k8s.example", False)
