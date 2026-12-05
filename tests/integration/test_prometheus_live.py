"""The harness judged on a real kube-prometheus-stack, not on a stand-in metric source.

Skipped unless ``SNIFFDOG_TEST_PROMETHEUS_URL`` points at a Prometheus that scrapes the kind cluster
(cAdvisor + kube-state-metrics, i.e. kube-prometheus-stack):

    helm install kps prometheus-community/kube-prometheus-stack -n monitoring \\
        --set grafana.enabled=false --set nodeExporter.enabled=false \\
        --set prometheus.prometheusSpec.scrapeInterval=10s \\
        --set prometheus.prometheusSpec.serviceMonitorSelectorNilUsesHelmValues=false
    kubectl -n monitoring port-forward svc/kps-kube-prometheus-stack-prometheus 19090:9090
    set SNIFFDOG_TEST_PROMETHEUS_URL=http://127.0.0.1:19090

Verification reads each Deployment's own ``memory_usage`` (working set as % of its limit) from Prometheus.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from backend.harness import (
    Action,
    ActionKind,
    Comparator,
    Evidence,
    Expectation,
    FixContract,
    FixHarness,
    FixMemory,
    K8sDeploymentExecutor,
    Outcome,
)
from backend.harness.causal import CausalConfig
from backend.harness.prometheus import PrometheusMetricSource, k8s_entity_id
from tests.integration.test_k8s_cluster import _run, cluster  # noqa: F401  (cluster is a fixture)

PROM_URL = os.getenv("SNIFFDOG_TEST_PROMETHEUS_URL")

pytestmark = pytest.mark.skipif(not PROM_URL, reason="SNIFFDOG_TEST_PROMETHEUS_URL not set")


def _wait_for_series(entity, metric, timeout=120):
    """Poll until Prometheus has a sample (own client: an httpx client belongs to one event loop)."""
    async def poll():
        src = PrometheusMetricSource(PROM_URL, max_age_seconds=90)
        try:
            end = time.time() + timeout
            while time.time() < end:
                v = await src.read(entity, metric)
                if v is not None:
                    return v
                await asyncio.sleep(3)
            return None
        finally:
            await src.client.aclose()

    return asyncio.run(poll())


def test_default_promql_templates_return_data_for_a_real_deployment(cluster):  # noqa: F811
    apps, ns = cluster
    entity = k8s_entity_id(ns, "leaky")
    usage = _wait_for_series(entity, "memory_usage")
    assert usage is not None, "kube-prometheus-stack never produced memory_usage for the test Deployment"
    assert 0 < usage < 100  # working set as a % of the 64Mi limit

    async def more():
        src = PrometheusMetricSource(PROM_URL, max_age_seconds=90)
        try:
            return (await src.read(entity, "available_replicas"),
                    await src.read(entity, "error_rate"),
                    await src.read(k8s_entity_id(ns, "nope"), "memory_usage"))
        finally:
            await src.client.aclose()

    avail, err, missing = asyncio.run(more())
    assert avail == 2.0
    # a series that does not exist is no data, never a value that could confirm a fix
    assert err is None and missing is None


def test_causal_canary_is_judged_on_live_prometheus_per_arm(cluster, tmp_path):  # noqa: F811
    from kubernetes import client

    from tests.harness_helpers import prediction

    apps, ns = cluster
    client.CoreV1Api().create_namespaced_service(ns, client.V1Service(
        metadata=client.V1ObjectMeta(name="leaky"),
        spec=client.V1ServiceSpec(selector={"app": "leaky"}, ports=[client.V1ServicePort(port=80)])))

    # `pause` uses ~0.3% of its limit: too little signal to judge a memory fix, and the test would
    # (rightly) come back inconclusive. nginx has a real working set.
    apps.patch_namespaced_deployment("leaky", ns, {"spec": {"template": {"spec": {"containers": [
        {"name": "app", "image": "nginx:1.27-alpine"}]}}}})
    end = time.time() + 240
    while time.time() < end:
        d = apps.read_namespaced_deployment("leaky", ns)
        if d.status.updated_replicas == 2 and d.status.ready_replicas == 2 and d.status.replicas == 2:
            break
        time.sleep(3)
    entity = k8s_entity_id(ns, "leaky")
    assert _wait_for_series(entity, "memory_usage") is not None
    src = PrometheusMetricSource(PROM_URL, max_age_seconds=90)  # the harness closes it after the run

    mem = FixMemory(tmp_path / "mem.sqlite3")
    h = FixHarness(mem, [], src, K8sDeploymentExecutor(apps, client.CoreV1Api()),
                   poll_interval=5.0, checkpoint_path=str(tmp_path / "ckpt.sqlite3"),
                   causal=CausalConfig(batch_seconds=15, warmup_seconds=20, ready_timeout_seconds=180))
    h.policy.allowed_namespaces = None
    c = FixContract(
        incident_id="prom1", entity_id=entity, failure_type="memory_pressure",
        hypothesis="working set is too close to the limit; a larger limit lowers pressure",
        actions=[Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="leaky", namespace=ns,
                        params={"increase_pct": 50})],
        expectations=[Expectation(metric="memory_usage", comparator=Comparator.DROP_PCT, value=20,
                                  within_seconds=240, sustain_seconds=0)],
        abort_if=[], risk="low",
    )
    mem.record_incident(prediction(pid=c.incident_id, entity_name="leaky", failure="memory_pressure",
                                   entity_id=entity))
    mem.add_proposed(c)

    report = asyncio.run(_run(h, c))
    assert report.outcome is Outcome.CONFIRMED, report.detail
    assert report.evidence is Evidence.CAUSAL, report.evidence
    live = apps.read_namespaced_deployment("leaky", ns)
    assert live.spec.template.spec.containers[0].resources.limits["memory"] == "96Mi"
    names = {d.metadata.name for d in apps.list_namespaced_deployment(ns).items}
    assert names == {"leaky"}, f"canary arms left behind: {names}"
