"""Sniffdog finds a real kube-prometheus-stack by itself: no URL, no port-forward, no second login.

Skipped unless ``SNIFFDOG_TEST_DISCOVERY`` is set, on a cluster that runs kube-prometheus-stack:

    helm install kps prometheus-community/kube-prometheus-stack -n monitoring --create-namespace \\
        --set grafana.enabled=false --set nodeExporter.enabled=false --set alertmanager.enabled=false \\
        --set prometheus.prometheusSpec.scrapeInterval=10s --wait

CI runs this on a kind cluster. ``SNIFFDOG_PROMETHEUS_URL`` must be unset: the point is that nobody set it.
"""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from backend.harness import kube
from backend.harness.prometheus import find_prometheus, forget_prometheus, k8s_entity_id
from tests.integration.test_k8s_cluster import CONTEXT, cluster  # noqa: F401  (cluster is a fixture)

pytestmark = pytest.mark.skipif(not os.getenv("SNIFFDOG_TEST_DISCOVERY"), reason="SNIFFDOG_TEST_DISCOVERY not set")


@pytest.fixture(autouse=True)
def nothing_configured(monkeypatch):
    monkeypatch.delenv("SNIFFDOG_PROMETHEUS_URL", raising=False)
    monkeypatch.delenv("PII_PROMETHEUS_URL", raising=False)
    monkeypatch.setenv("SNIFFDOG_KUBE_CONTEXT", CONTEXT)
    forget_prometheus()
    yield
    forget_prometheus()


def test_prometheus_is_found_and_a_real_deployment_is_measured_through_the_api_server(cluster):  # noqa: F811
    apps, ns = cluster
    found = find_prometheus(kube.api_client)
    assert found is not None, "no Prometheus was found in the cluster"
    assert found.service is not None and found.service.namespace == "monitoring"
    assert "found in the cluster" in found.label

    async def wait_for_usage(timeout=300):
        source = found.source()
        try:
            end = time.time() + timeout
            while time.time() < end:
                value = await source.read(k8s_entity_id(ns, "leaky"), "memory_usage")
                if value is not None:
                    return value
                await asyncio.sleep(5)
            return None
        finally:
            await source.aclose()

    usage = asyncio.run(wait_for_usage())
    assert usage is not None, f"{found.label} never returned memory_usage for the test Deployment"
    assert 0 < usage < 100  # the working set as a % of the 64Mi limit: the number an OOM fix is judged on

    with found.client() as http:  # the agent's own PromQL goes through the same door
        body = http.get("/api/v1/query", params={"query": "count(up)"}).json()
    assert body["status"] == "success" and body["data"]["result"]


def test_the_doctor_sees_the_cluster_what_this_account_may_do_and_the_metrics(monkeypatch):
    from typer.testing import CliRunner

    from sniffdog.cli import app

    monkeypatch.setenv("SNIFFDOG_AGENT_MODEL", "ollama:none")  # no model key in CI; the model check is not the point
    result = CliRunner().invoke(app, ["doctor", "--quick", "--json"])
    checks = {c["name"]: c for c in json.loads(result.output)}
    assert checks["cluster"]["ok"] is True and "Kubernetes v" in checks["cluster"]["detail"]
    assert checks["access"]["ok"] is True, checks["access"]
    assert checks["metrics"]["ok"] is True and "found in the cluster" in checks["metrics"]["detail"], checks["metrics"]
    assert result.exit_code == 0, result.output
