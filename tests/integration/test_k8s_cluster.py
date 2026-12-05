"""Real-cluster validation of the Kubernetes executor and the canary loop.

Skipped unless a cluster is reachable. Run against a throwaway kind cluster:

    kind create cluster --name sniffdog-test
    .venv\\Scripts\\python -m pytest tests/integration -q

Everything is created in a dedicated namespace that is deleted afterwards. The
workload is the `pause` image, so no registry pull is needed on a kind node.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid

import pytest

kubernetes = pytest.importorskip("kubernetes")
from kubernetes import client, config  # noqa: E402
from kubernetes.client.rest import ApiException  # noqa: E402

from backend.harness import (  # noqa: E402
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
from backend.harness.contract import AbortCondition  # noqa: E402

CONTEXT = os.getenv("SNIFFDOG_TEST_KUBE_CONTEXT", "kind-sniffdog-test")
IMAGE = "registry.k8s.io/pause:3.10"
ENTITY = "svc:leaky"


def _load() -> client.AppsV1Api:
    try:
        config.load_kube_config(context=CONTEXT)
        api = client.AppsV1Api()
        client.VersionApi().get_code(_request_timeout=4)
        return api
    except Exception as exc:  # no kubeconfig, wrong context, or cluster down
        if os.getenv("SNIFFDOG_REQUIRE_CLUSTER"):  # CI: an unreachable cluster is a failure, not a skip
            pytest.fail(f"cluster '{CONTEXT}' not reachable: {exc}")
        pytest.skip(f"cluster '{CONTEXT}' not reachable: {type(exc).__name__}")


@pytest.fixture()
def cluster():
    apps = _load()
    core = client.CoreV1Api()
    ns = f"sniffdog-it-{uuid.uuid4().hex[:6]}"
    core.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name=ns)))
    dep = client.V1Deployment(
        metadata=client.V1ObjectMeta(name="leaky"),
        spec=client.V1DeploymentSpec(
            replicas=2,
            selector=client.V1LabelSelector(match_labels={"app": "leaky"}),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels={"app": "leaky"}),
                spec=client.V1PodSpec(containers=[client.V1Container(
                    name="app", image=IMAGE,
                    resources=client.V1ResourceRequirements(
                        requests={"memory": "16Mi"}, limits={"memory": "64Mi"}),
                )]),
            ),
        ),
    )
    apps.create_namespaced_deployment(ns, dep)
    _wait_ready(apps, ns, 2)
    try:
        yield apps, ns
    finally:
        try:
            core.delete_namespace(ns)
        except ApiException:
            pass


def _wait_ready(apps, ns, want, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        d = apps.read_namespaced_deployment("leaky", ns)
        if (d.status.ready_replicas or 0) == want and d.spec.replicas == want:
            return
        time.sleep(2)
    raise AssertionError(f"deployment did not reach {want} ready replicas")


class ClusterMetrics:
    """Reads the live Deployment: `ready_replicas` and `memory_limit_mi` act as telemetry."""

    def __init__(self, apps, ns):
        self.apps, self.ns = apps, ns

    def list_metrics(self, entity):
        return ["ready_replicas", "memory_limit_mi"]

    async def read(self, entity, metric):
        d = await asyncio.to_thread(self.apps.read_namespaced_deployment, "leaky", self.ns)
        if metric == "ready_replicas":
            return float(d.status.ready_replicas or 0)
        if metric == "memory_limit_mi":
            lim = d.spec.template.spec.containers[0].resources.limits["memory"]
            return float(lim.removesuffix("Mi"))
        return None


def _contract(ns, *, actions, expectations, abort=None):
    return FixContract(
        incident_id="it1", entity_id=ENTITY, failure_type="degraded_throughput",
        hypothesis="capacity shortfall; adding capacity restores throughput",
        actions=actions, expectations=expectations, abort_if=abort or [], risk="low",
    )


def _harness(apps, ns, tmp_path):
    mem = FixMemory(tmp_path / "mem.sqlite3")
    h = FixHarness(mem, [], ClusterMetrics(apps, ns), K8sDeploymentExecutor(apps),
                   poll_interval=2.0, checkpoint_path=str(tmp_path / "ckpt.sqlite3"))
    return h, mem


def _register(mem, c):
    from tests.harness_helpers import prediction
    p = prediction(pid=c.incident_id, entity_name="leaky", failure="degraded_throughput", entity_id=ENTITY)
    mem.record_incident(p)
    mem.add_proposed(c)


def test_executor_dry_run_apply_and_rollback_against_the_real_api(cluster):
    apps, ns = cluster
    ex = K8sDeploymentExecutor(apps)
    mem_action = Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="leaky", namespace=ns,
                        params={"increase_pct": 50})
    scale = Action(kind=ActionKind.SCALE_DEPLOYMENT, target="leaky", namespace=ns, params={"delta": 1})

    async def go():
        sm, ss = await ex.snapshot(mem_action), await ex.snapshot(scale)
        assert ss["replicas"] == 2 and sm["memory_limits"]["app"] == "64Mi"

        dry = await ex.dry_run(mem_action, sm)
        assert dry.ok, dry.detail
        live = apps.read_namespaced_deployment("leaky", ns)
        assert live.spec.template.spec.containers[0].resources.limits["memory"] == "64Mi"  # dry-run is inert

        assert (await ex.apply(mem_action, sm)).ok
        live = apps.read_namespaced_deployment("leaky", ns)
        assert live.spec.template.spec.containers[0].resources.limits["memory"] == "96Mi"

        assert (await ex.apply(scale, ss)).ok
        assert apps.read_namespaced_deployment("leaky", ns).spec.replicas == 3

        assert (await ex.rollback(scale, ss)).ok
        assert (await ex.rollback(mem_action, sm)).ok
        live = apps.read_namespaced_deployment("leaky", ns)
        assert live.spec.replicas == 2
        assert live.spec.template.spec.containers[0].resources.limits["memory"] == "64Mi"

    asyncio.run(go())


def test_server_side_dry_run_rejects_what_the_api_server_rejects(cluster):
    apps, ns = cluster
    ex = K8sDeploymentExecutor(apps)
    missing = Action(kind=ActionKind.SCALE_DEPLOYMENT, target="does-not-exist", namespace=ns, params={"delta": 1})

    async def go():
        with pytest.raises(ApiException):  # snapshot hits the real API and the target is absent
            await ex.snapshot(missing)

    asyncio.run(go())


def test_canary_confirmed_on_a_real_cluster(cluster, tmp_path):
    apps, ns = cluster
    h, mem = _harness(apps, ns, tmp_path)
    c = _contract(
        ns,
        actions=[Action(kind=ActionKind.SCALE_DEPLOYMENT, target="leaky", namespace=ns, params={"delta": 1})],
        expectations=[Expectation(metric="ready_replicas", comparator=Comparator.GE, value=3,
                                  within_seconds=90, sustain_seconds=4)],
    )
    _register(mem, c)
    # the deployment lives in a generated namespace, which the incident's own workload name cannot encode
    h.policy.allowed_namespaces = None
    report = asyncio.run(_run(h, c))
    assert report.outcome is Outcome.CONFIRMED, report.detail
    assert report.evidence is Evidence.CANARY
    assert apps.read_namespaced_deployment("leaky", ns).spec.replicas == 3  # kept


def test_canary_refuted_is_rolled_back_on_a_real_cluster(cluster, tmp_path):
    apps, ns = cluster
    h, mem = _harness(apps, ns, tmp_path)
    c = _contract(
        ns,
        actions=[Action(kind=ActionKind.SCALE_DEPLOYMENT, target="leaky", namespace=ns, params={"delta": 1})],
        expectations=[Expectation(metric="ready_replicas", comparator=Comparator.GE, value=10,
                                  within_seconds=20, sustain_seconds=0)],  # impossible: must be refuted
    )
    _register(mem, c)
    report = asyncio.run(_run(h, c))
    assert report.outcome is Outcome.REFUTED, report.detail
    live = apps.read_namespaced_deployment("leaky", ns)
    assert live.spec.replicas == 2  # restored by the real rollback
    assert mem.get_attempt(c.id).outcome is Outcome.REFUTED


def test_canary_aborts_and_rolls_back_when_the_change_trips_a_guard(cluster, tmp_path):
    apps, ns = cluster
    h, mem = _harness(apps, ns, tmp_path)
    c = _contract(
        ns,
        actions=[Action(kind=ActionKind.SCALE_DEPLOYMENT, target="leaky", namespace=ns, params={"delta": 1})],
        expectations=[Expectation(metric="ready_replicas", comparator=Comparator.GE, value=99,
                                  within_seconds=120)],
        # replicas going up *is* the guard condition here: trips as soon as the 3rd pod is ready
        abort=[AbortCondition(metric="ready_replicas", comparator=Comparator.GE, value=3, grace_seconds=0)],
    )
    _register(mem, c)
    report = asyncio.run(_run(h, c))
    assert report.outcome is Outcome.ABORTED, report.detail
    assert apps.read_namespaced_deployment("leaky", ns).spec.replicas == 2


def test_causal_canary_arms_are_valid_and_isolated_on_a_real_api_server(cluster):
    """Clone arms pass real API validation, serve under the same pod labels, and the original Deployment
    (whose selector app=leaky also matches the arm pods) neither adopts nor counts them."""
    apps, ns = cluster
    core = client.CoreV1Api()
    ex = K8sDeploymentExecutor(apps)
    c = _contract(ns, actions=[Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="leaky", namespace=ns,
                                      params={"increase_pct": 50})],
                  expectations=[Expectation(metric="memory_limit_mi", comparator=Comparator.GE, value=1,
                                            within_seconds=60)])

    async def go():
        snap = await ex.snapshot(c.actions[0])
        assert (await ex.dry_run_arms(c, {"0": snap}, "two_arm", replicas=1)).ok
        arms = await ex.create_arms(c, {"0": snap}, "two_arm", replicas=1)
        try:
            end = time.time() + 120
            while not await ex.arms_ready(arms):
                assert time.time() < end, "arms never became ready"
                await asyncio.sleep(2)
            pods = core.list_namespaced_pod(ns, label_selector="app=leaky").items
            assert len(pods) == 4  # 2 original + 1 treatment + 1 baseline, all behind app=leaky
            arm_pods = [p for p in pods if (p.metadata.labels or {}).get("sniffdog.io/arm")]
            assert {p.metadata.labels["sniffdog.io/arm"] for p in arm_pods} == {"treatment", "baseline"}
            for p in arm_pods:  # owned by the arm's ReplicaSet, never adopted by the original's
                assert p.metadata.owner_references[0].name.startswith(arms[
                    "treatment" if p.metadata.labels["sniffdog.io/arm"] == "treatment" else "control"]["name"])
            treat = apps.read_namespaced_deployment(arms["treatment"]["name"], ns)
            assert treat.spec.template.spec.containers[0].resources.limits["memory"] == "96Mi"
            live = apps.read_namespaced_deployment("leaky", ns)
            assert live.spec.template.spec.containers[0].resources.limits["memory"] == "64Mi"  # untouched
            assert live.status.replicas == 2 and live.status.ready_replicas == 2  # arm pods not counted
        finally:
            await ex.delete_arms(arms)
        end = time.time() + 60
        while time.time() < end:
            names = {d.metadata.name for d in apps.list_namespaced_deployment(ns).items}
            if names == {"leaky"}:
                break
            await asyncio.sleep(2)
        assert names == {"leaky"}

    asyncio.run(go())


# ── the whole causal canary on a real cluster ────────────────────────────────

class PerArmMetrics:
    """Reads each Deployment's own memory limit: a real per-arm signal (the treatment clone carries the
    change, the control clone does not). Non-k8s entities resolve to the workload under test."""

    def __init__(self, apps, ns):
        self.apps, self.ns = apps, ns

    def list_metrics(self, entity):
        return ["memory_limit_mi"]

    async def read(self, entity, metric):
        if metric != "memory_limit_mi":
            return None
        ns, name = self.ns, "leaky"
        if entity.startswith("k8s/"):
            _, ns, name = entity.split("/", 2)
        try:
            d = await asyncio.to_thread(self.apps.read_namespaced_deployment, name, ns)
        except ApiException:
            return None
        return float(d.spec.template.spec.containers[0].resources.limits["memory"].removesuffix("Mi"))


def _causal_harness(apps, ns, tmp_path):
    from backend.harness.causal import CausalConfig

    mem = FixMemory(tmp_path / "mem.sqlite3")
    h = FixHarness(mem, [], PerArmMetrics(apps, ns), K8sDeploymentExecutor(apps, client.CoreV1Api()),
                   poll_interval=2.0, checkpoint_path=str(tmp_path / "ckpt.sqlite3"),
                   causal=CausalConfig(batch_seconds=6, warmup_seconds=4, ready_timeout_seconds=150))
    return h, mem


def _memory_contract(ns):
    return _contract(
        ns,
        actions=[Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="leaky", namespace=ns, params={"increase_pct": 50})],
        expectations=[Expectation(metric="memory_limit_mi", comparator=Comparator.RISE_PCT, value=20,
                                  within_seconds=90, sustain_seconds=0)],
    )


def _wait_only_original(apps, ns, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        names = {d.metadata.name for d in apps.list_namespaced_deployment(ns).items}
        if names == {"leaky"}:
            return names
        time.sleep(2)
    return names


def test_causal_canary_end_to_end_on_a_real_cluster(cluster, tmp_path):
    """arms created -> judged per arm -> promoted to the real Deployment -> arms removed -> evidence=causal."""
    apps, ns = cluster
    client.CoreV1Api().create_namespaced_service(ns, client.V1Service(
        metadata=client.V1ObjectMeta(name="leaky"),
        spec=client.V1ServiceSpec(selector={"app": "leaky"}, ports=[client.V1ServicePort(port=80)])))
    h, mem = _causal_harness(apps, ns, tmp_path)
    c = _memory_contract(ns)
    _register(mem, c)

    report = asyncio.run(_run(h, c))
    assert report.outcome is Outcome.CONFIRMED, report.detail
    assert report.evidence is Evidence.CAUSAL, report.evidence
    assert "causal canary" in report.detail and "promoted" in report.detail
    live = apps.read_namespaced_deployment("leaky", ns)
    assert live.spec.template.spec.containers[0].resources.limits["memory"] == "96Mi"  # promoted, 64Mi * 1.5
    assert _wait_only_original(apps, ns) == {"leaky"}  # both clone arms are gone
    causal = mem.get_attempt(c.id).detail["causal"]["memory_limit_mi"]
    assert causal["decision"] == "confirmed" and causal["effect"] > 0.4  # 96Mi vs 64Mi = +50%


def test_a_worker_with_no_service_is_never_cloned_on_a_real_cluster(cluster, tmp_path):
    """No Service routes to the Deployment, so it looks like a worker: fall back to before/after, create nothing."""
    apps, ns = cluster
    h, mem = _causal_harness(apps, ns, tmp_path)
    c = _memory_contract(ns)
    _register(mem, c)

    dry = asyncio.run(_dry(h, c))
    assert "not safe to clone" in dry.detail and "double-processing" in dry.detail
    assert {d.metadata.name for d in apps.list_namespaced_deployment(ns).items} == {"leaky"}

    h2, mem2 = _causal_harness(apps, ns, tmp_path / "second")
    c2 = _memory_contract(ns)
    _register(mem2, c2)
    report = asyncio.run(_run(h2, c2))
    assert report.outcome is Outcome.CONFIRMED and report.evidence is Evidence.CANARY  # plain before/after
    assert _wait_only_original(apps, ns) == {"leaky"}


async def _dry(h, c):
    try:
        return await h.execute(c.id, dry_run_only=True)
    finally:
        await h.aclose()


async def _run(h, c):
    try:
        return await h.execute(c.id, approved_by="integration-test")
    finally:
        await h.aclose()


# ── container patches (referee): treatment arm only, direct apply/rollback, unpullable images ──────────

def _patch_contract(ns, **patch):
    from backend.harness.contract import ContainerPatch

    return _contract(ns, actions=[Action(kind=ActionKind.PATCH_CONTAINER, target="leaky", namespace=ns,
                                         container_patch=ContainerPatch(container="app", **patch))],
                     expectations=[Expectation(metric="ready_replicas", comparator=Comparator.GE, value=1,
                                               within_seconds=60)])


def _env(apps, ns, name):
    d = apps.read_namespaced_deployment(name, ns)
    return {e.name: e.value for e in (d.spec.template.spec.containers[0].env or [])}


def test_container_patch_reaches_only_the_treatment_arm(cluster):
    apps, ns = cluster
    ex = K8sDeploymentExecutor(apps, client.CoreV1Api())
    c = _patch_contract(ns, env={"FOO": "bar"})
    snap = asyncio.run(ex.snapshot(c.actions[0]))
    arms = asyncio.run(ex.create_arms(c, {"0": snap}, "two_arm", replicas=1))
    try:
        end = time.time() + 120
        while not asyncio.run(ex.arms_ready(arms)):
            assert time.time() < end, "arms never became ready"
            time.sleep(2)
        assert _env(apps, ns, arms["treatment"]["name"]) == {"FOO": "bar"}
        assert _env(apps, ns, arms["control"]["name"]) == {}
        assert _env(apps, ns, "leaky") == {}  # the original is never touched by a canary
    finally:
        asyncio.run(ex.delete_arms(arms))


def test_container_patch_applies_and_rolls_back_on_the_real_deployment(cluster):
    apps, ns = cluster
    ex = K8sDeploymentExecutor(apps, client.CoreV1Api())
    action = _patch_contract(ns, env={"FOO": "bar"}).actions[0]
    snap = asyncio.run(ex.snapshot(action))
    assert asyncio.run(ex.apply(action, snap)).ok
    assert _env(apps, ns, "leaky") == {"FOO": "bar"}
    assert asyncio.run(ex.rollback(action, snap)).ok
    assert _env(apps, ns, "leaky") == {}


def test_an_unpullable_image_is_diagnosed_on_the_treatment_arm(cluster):
    apps, ns = cluster
    ex = K8sDeploymentExecutor(apps, client.CoreV1Api())
    c = _patch_contract(ns, image="registry.invalid/none:0")
    arms = asyncio.run(ex.create_arms(c, {"0": asyncio.run(ex.snapshot(c.actions[0]))}, "two_arm", replicas=1))
    try:
        end, problem = time.time() + 90, None
        while time.time() < end and not problem:
            problem = asyncio.run(ex.arm_problem(arms))
            time.sleep(3)
        assert problem and ("ErrImagePull" in problem or "ImagePullBackOff" in problem), problem
    finally:
        asyncio.run(ex.delete_arms(arms))
