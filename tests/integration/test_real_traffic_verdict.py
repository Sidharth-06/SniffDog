"""A verdict measured on real traffic: a real cluster, a real Prometheus, requests arriving through a Service.

The workload is a small web server that keeps some memory on every request it answers (a leak that only
shows under traffic). A load generator calls it through its Service the whole time. Two fixes are submitted
to the referee the way an outside agent would submit them:

* the real fix (an env change that stops the leak) must be proven against the unchanged copy;
* a placebo (an env change that does nothing) must not be.

Nothing here is simulated: the copies are real Deployments behind the real Service, both take the load
generator's requests, and memory is read from cAdvisor through the Prometheus that Sniffdog found by itself.
The claim is on memory after an env change, so the metric is not moved by the change itself.

Skipped unless ``SNIFFDOG_TEST_TRAFFIC`` is set, on a cluster that runs kube-prometheus-stack (see
test_prometheus_discovery.py for the install). Each test takes several minutes. CI runs it on kind.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid

import pytest

kubernetes = pytest.importorskip("kubernetes")
from kubernetes import client  # noqa: E402
from kubernetes.client.rest import ApiException  # noqa: E402

from backend.harness import FixHarness, FixMemory, K8sDeploymentExecutor, kube  # noqa: E402
from backend.harness.causal import CausalConfig  # noqa: E402
from backend.harness.collab import Workspace  # noqa: E402
from backend.harness.contract import ContainerPatch  # noqa: E402
from backend.harness.prometheus import find_prometheus, forget_prometheus, k8s_entity_id  # noqa: E402
from backend.harness.referee import Claim, Referee, Submission  # noqa: E402
from tests.integration.test_k8s_cluster import CONTEXT, _load  # noqa: E402

pytestmark = pytest.mark.skipif(not os.getenv("SNIFFDOG_TEST_TRAFFIC"), reason="SNIFFDOG_TEST_TRAFFIC not set")

LEAK_KB = "256"  # kept per request; at a few requests a second per pod this is tens of MiB a minute
SERVER = """
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

kept = []
leak = int(os.environ.get("LEAK_KB", "0")) * 1024


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if leak:
            kept.append(os.urandom(leak))  # random bytes: the pages are really resident
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


HTTPServer(("", 8080), Handler).serve_forever()
"""
CALLER = "while true; do wget -q -T 2 -O /dev/null http://web/ ; sleep 0.08; done"


def _deployment(name, labels, container, replicas):
    return client.V1Deployment(
        metadata=client.V1ObjectMeta(name=name),
        spec=client.V1DeploymentSpec(
            replicas=replicas, selector=client.V1LabelSelector(match_labels=labels),
            template=client.V1PodTemplateSpec(metadata=client.V1ObjectMeta(labels=labels),
                                              spec=client.V1PodSpec(containers=[container]))))


@pytest.fixture()
def traffic(monkeypatch):
    """A namespace with the leaking web server behind a Service, and a caller sending it requests."""
    monkeypatch.delenv("SNIFFDOG_PROMETHEUS_URL", raising=False)
    monkeypatch.delenv("PII_PROMETHEUS_URL", raising=False)
    monkeypatch.delenv("SNIFFDOG_CLONE", raising=False)
    monkeypatch.setenv("SNIFFDOG_KUBE_CONTEXT", CONTEXT)
    forget_prometheus()
    apps = _load()
    core = client.CoreV1Api()
    ns = f"sniffdog-traffic-{uuid.uuid4().hex[:6]}"
    core.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name=ns)))
    web = client.V1Container(
        name="app", image="python:3.12-alpine", command=["python", "-u", "-c", SERVER],
        env=[client.V1EnvVar(name="LEAK_KB", value=LEAK_KB)],
        ports=[client.V1ContainerPort(container_port=8080, name="http")],
        resources=client.V1ResourceRequirements(requests={"memory": "64Mi"}, limits={"memory": "768Mi"}))
    apps.create_namespaced_deployment(ns, _deployment("web", {"app": "web"}, web, replicas=2))
    core.create_namespaced_service(ns, client.V1Service(
        metadata=client.V1ObjectMeta(name="web"),
        spec=client.V1ServiceSpec(selector={"app": "web"},
                                  ports=[client.V1ServicePort(name="http", port=80, target_port=8080)])))
    caller = client.V1Container(name="caller", image="busybox:1.36", command=["sh", "-c", CALLER])
    apps.create_namespaced_deployment(ns, _deployment("caller", {"app": "caller"}, caller, replicas=2))
    try:
        _wait_ready(apps, ns, "web", 2)
        _wait_ready(apps, ns, "caller", 2)
        yield apps, core, ns
    finally:
        forget_prometheus()
        try:
            core.delete_namespace(ns)
        except ApiException:
            pass


def _wait_ready(apps, ns, name, want, timeout=300):
    end = time.time() + timeout
    while time.time() < end:
        d = apps.read_namespaced_deployment(name, ns)
        if (d.status.ready_replicas or 0) >= want:
            return
        time.sleep(3)
    raise AssertionError(f"{ns}/{name} did not reach {want} ready replicas")


def _referee_verdict(apps, core, ns, tmp_path, env: dict[str, str]) -> dict:
    """Submit one env change as an outside agent, approve the test, and return what the referee says."""
    found = find_prometheus(kube.api_client)
    assert found is not None, "no Prometheus was found in the cluster"

    async def go():
        source = found.source()
        mem = FixMemory(tmp_path / "mem.sqlite3")
        h = FixHarness(mem, [], source, K8sDeploymentExecutor(apps, core), poll_interval=10.0,
                       checkpoint_path=str(tmp_path / "ckpt.sqlite3"),
                       causal=CausalConfig(batch_seconds=30, warmup_seconds=45, ready_timeout_seconds=300))
        try:
            end = time.time() + 300  # the workload has to be visible in Prometheus before a fix can be judged
            while await source.read(k8s_entity_id(ns, "web"), "memory_usage") is None:
                assert time.time() < end, f"{found.label} never returned memory_usage for {ns}/web"
                await asyncio.sleep(5)
            ws = Workspace(mem)
            agent, _ = ws.create_agent("bits")
            ref = Referee(h, workspace=ws)
            sub = await ref.submit(Submission(
                workload={"namespace": ns, "deployment": "web"},
                change=[ContainerPatch(container="app", env=env)],
                claim=Claim(metric="memory_usage", direction="down", min_effect_pct=15, within_seconds=480),
            ), agent)
            assert sub["status"] == "awaiting_approval" and sub["verification"] == "causal", sub
            return await ref.approve(sub["submission_id"], by="ci")
        finally:
            await h.aclose()
            await source.aclose()

    return asyncio.run(go())


def _unchanged(apps, ns):
    """The original Deployment still has the leak configured, and the copies are gone."""
    end = time.time() + 120
    while time.time() < end:
        names = {d.metadata.name for d in apps.list_namespaced_deployment(ns).items}
        if names == {"web", "caller"}:
            break
        time.sleep(3)
    assert names == {"web", "caller"}, names
    web = apps.read_namespaced_deployment("web", ns)
    assert {e.name: e.value for e in web.spec.template.spec.containers[0].env}.get("LEAK_KB") == LEAK_KB
    assert set((e.name for e in web.spec.template.spec.containers[0].env)) == {"LEAK_KB"}


def test_a_real_fix_is_proven_on_live_traffic(traffic, tmp_path):
    apps, core, ns = traffic
    r = _referee_verdict(apps, core, ns, tmp_path, {"LEAK_KB": "0"})
    v = r["verdict"]
    assert r["outcome"] == "confirmed" and r["evidence"] == "causal", r
    assert v["sentence"].startswith("Proven: memory use fell"), v["sentence"]
    assert "Note:" not in v["sentence"]  # an env change does not move memory-as-a-share-of-its-limit by itself
    assert v["effect_pct"] is not None and abs(v["effect_pct"]) >= 15, v
    assert v["ci_pct"] is not None and min(v["ci_pct"]) > 0, v  # the whole interval is on the side of a benefit
    assert r["production_touched"] is False
    _unchanged(apps, ns)


def test_a_placebo_is_not_proven_on_live_traffic(traffic, tmp_path):
    apps, core, ns = traffic
    r = _referee_verdict(apps, core, ns, tmp_path, {"UNRELATED_SETTING": "1"})
    assert r["outcome"] != "confirmed", r  # both copies leak alike: there is nothing to prove
    assert r["production_touched"] is False
    _unchanged(apps, ns)
