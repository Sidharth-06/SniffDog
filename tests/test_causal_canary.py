"""The causal canary inside the fix graph: proof by controlled comparison, original untouched until proven."""

import asyncio
import math

import pytest

from backend.harness import Action, ActionKind, FixHarness, FixMemory, Outcome
from backend.harness.causal import CausalConfig
from backend.harness.contract import Evidence
from backend.harness.executors import ARM_LABEL, CONTRACT_LABEL, K8sDeploymentExecutor

from .harness_helpers import FakeClock, RealishExecutor, contract, prediction

FAST = CausalConfig(batch_seconds=20, warmup_seconds=10)  # 4 polls per batch at a 5s poll


def run(coro):
    return asyncio.run(coro)


class ArmWorld:
    """memory_usage per arm. Arms are told apart by name: <dep>-sdt* treatment, <dep>-sdb* baseline."""

    def __init__(self, clock: FakeClock, scenario: str) -> None:
        self.clock, self.scenario, self.promoted_at = clock, scenario, None
        self.reads: list[str] = []

    @staticmethod
    def role(entity: str) -> str:
        return "treatment" if "-sdt" in entity else "baseline" if "-sdb" in entity else "original"

    def value(self, role: str, t: float) -> float | None:
        if self.scenario == "real_fix":
            if role == "treatment":
                return 55.0
            healed = self.promoted_at is not None and t - self.promoted_at > 10
            return 55.0 if healed and role == "original" else 92.0
        if self.scenario == "traffic_drop":  # load falls for everyone at t=60: nothing the fix did
            return 92.0 if t < 60 else 52.0
        if self.scenario == "harmful":
            return 125.0 if role == "treatment" else 92.0
        if self.scenario == "no_arm_telemetry":
            return 92.0 if not self.reads[-1].startswith("k8s/") else None
        raise ValueError(self.scenario)

    def list_metrics(self, entity: str) -> list[str]:
        return ["memory_usage"]

    async def read(self, entity: str, metric: str):
        self.reads.append(entity)
        if metric != "memory_usage":
            return None
        v = self.value(self.role(entity), self.clock.t)
        if v is None:
            return None
        phase = {"treatment": 0.0, "baseline": 2.0, "original": 4.0}[self.role(entity)]
        return v + 0.4 * math.sin(self.clock.t / 7.0 + phase)  # small, deterministic jitter


def rig(scenario: str, *, causal=FAST):
    clock = FakeClock()
    world = ArmWorld(clock, scenario)
    executor = RealishExecutor(on_apply=lambda a: setattr(world, "promoted_at", world.promoted_at or clock.t))
    memory = FixMemory()
    harness = FixHarness(memory, [], world, executor, poll_interval=5.0, clock=clock.now, sleep=clock.sleep,
                         causal=causal)
    events: list[dict] = []
    harness.subscribe(events.append)
    return harness, executor, memory, events


def add(memory, c):
    memory.record_incident(prediction(pid=c.incident_id))
    memory.add_proposed(c)
    return c


def test_a_real_fix_is_causally_confirmed_then_promoted():
    h, ex, mem, events = rig("real_fix")
    c = add(mem, contract(cid="fc_real", within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED, report.detail
    assert report.evidence is Evidence.CAUSAL
    assert [a.kind for a in ex.applied] == [ActionKind.PATCH_MEMORY_LIMIT]  # promoted to the real workload
    assert ex.arms == {}  # arms cleaned up
    assert "causal canary: causally confirmed" in report.detail and "promoted" in report.detail
    assert "caveat: memory_usage" in report.detail  # % of the limit the fix raises: partly mechanical
    causal = mem.get_attempt(c.id).detail["causal"]
    assert causal["memory_usage"]["effect"] > 0.3 and causal["memory_usage"]["lower"] > 0
    kinds = [e["type"] for e in events]
    assert kinds.index("canary_started") < kinds.index("canary_verdict") < kinds.index("promote")


def test_a_traffic_drop_fools_before_after_but_not_the_causal_canary():
    # before/after only: the global drop at t=60 looks like a 43% improvement -> a false "confirmed"
    h, ex, mem, _ = rig("traffic_drop", causal=None)
    c = add(mem, contract(cid="fc_naive", within=300, sustain=20))
    naive = run(h.execute(c.id, approved_by="alice"))
    assert naive.outcome is Outcome.CONFIRMED and naive.evidence is Evidence.CANARY

    # causal canary: both arms see the same drop, so the fix earns no credit and is never applied
    h, ex, mem, _ = rig("traffic_drop")
    c = add(mem, contract(cid="fc_causal", within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.REFUTED, report.detail
    assert report.evidence is Evidence.CAUSAL
    assert ex.applied == [] and ex.rolled_back == [] and ex.arms == {}
    assert "original workload never changed" in report.detail


def test_a_harmful_fix_aborts_on_the_canary_and_never_touches_the_workload():
    h, ex, mem, _ = rig("harmful")
    c = add(mem, contract(cid="fc_harm", within=300))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.ABORTED, report.detail
    assert ex.applied == [] and ex.arms == {}


def test_a_crash_mid_canary_removes_the_arms_and_leaves_the_workload_alone():
    h, ex, mem, _ = rig("real_fix")
    c = add(mem, contract(cid="fc_crash", within=300))
    world = h.metrics
    original_read = world.read

    async def flaky(entity, metric):
        if h._clock() > 40:
            raise RuntimeError("telemetry backend exploded")
        return await original_read(entity, metric)

    world.read = flaky
    with pytest.raises(RuntimeError):
        run(h.execute(c.id, approved_by="alice"))
    att = mem.get_attempt(c.id)
    assert att.outcome is Outcome.INCONCLUSIVE
    assert "original workload untouched" in att.detail["detail"]
    assert ex.arms == {} and ex.applied == [] and ex.rolled_back == []


def test_capacity_changes_fall_back_to_before_after_and_say_why():
    h, ex, mem, _ = rig("real_fix")
    c = contract(cid="fc_scale", within=300)
    c.actions = [Action(kind=ActionKind.SCALE_DEPLOYMENT, target="checkout-api", params={"delta": 1})]
    add(mem, c)
    report = run(h.execute(c.id, dry_run_only=True))
    assert "before/after (a capacity change" in report.detail


def test_dry_run_names_the_design_and_the_arms():
    h, ex, mem, _ = rig("real_fix")
    c = add(mem, contract(cid="fc_dry0001", within=300))
    report = run(h.execute(c.id, dry_run_only=True))
    assert report.status == "dry_run"
    assert "causal canary (two_arm): checkout-api-sdtdry000 (treatment) vs checkout-api-sdbdry000" in report.detail
    assert ex.arms == {}  # a dry run creates nothing


def test_without_per_arm_telemetry_it_falls_back_instead_of_guessing():
    h, ex, mem, _ = rig("no_arm_telemetry")
    c = add(mem, contract(cid="fc_blind", within=300))
    report = run(h.execute(c.id, dry_run_only=True))
    assert "before/after (no per-workload telemetry" in report.detail


# ── the Kubernetes arms ──────────────────────────────────────────────────────

class FakeApps:
    def __init__(self):
        self.created, self.deleted, self.dry = [], [], []
        self.original = {
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": "checkout-api", "namespace": "shop",
                         "labels": {"app": "checkout", "app.kubernetes.io/instance": "argo-app"}},
            "spec": {"replicas": 4, "selector": {"matchLabels": {"app": "checkout"}},
                     "template": {"metadata": {"labels": {"app": "checkout", "tier": "web"}},
                                  "spec": {"containers": [{"name": "app", "image": "shop/checkout:1.4",
                                                           "resources": {"limits": {"memory": "512Mi"}}}]}}},
        }

    def read_namespaced_deployment(self, name, ns):
        assert (name, ns) == ("checkout-api", "shop")
        return self.original

    def create_namespaced_deployment(self, ns, body, dry_run=None):
        (self.dry if dry_run else self.created).append(body)

    def read_namespaced_deployment_status(self, name, ns):
        return {"status": {"availableReplicas": 1}}

    def delete_namespaced_deployment(self, name, ns, propagation_policy=None):
        if name.endswith("gone"):
            err = RuntimeError("not found")
            err.status = 404
            raise err
        self.deleted.append(name)


def test_kubernetes_arms_are_safe_clones_behind_the_same_service():
    apps = FakeApps()
    ex = K8sDeploymentExecutor(apps)
    c = contract(cid="fc_k8s00001", within=300)
    c.actions = [Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="checkout-api", namespace="shop",
                        params={"increase_pct": 50})]
    snap = {"replicas": 4, "memory_limits": {"app": "512Mi"}}  # what snapshot() records
    arms = run(ex.create_arms(c, {"0": snap}, "two_arm", replicas=1))
    treatment, baseline = apps.created
    for body, role in ((treatment, "treatment"), (baseline, "baseline")):
        assert body["spec"]["replicas"] == 1
        pod_labels = body["spec"]["template"]["metadata"]["labels"]
        assert pod_labels["app"] == "checkout" and pod_labels[ARM_LABEL] == role  # same Service, marked arm
        assert body["spec"]["selector"]["matchLabels"][ARM_LABEL] == role
        assert body["spec"]["selector"]["matchLabels"][CONTRACT_LABEL] == "fc_k8s00001"
        assert "app.kubernetes.io/instance" not in body["metadata"]["labels"]  # never adopted/pruned by Argo CD
    limit = lambda b: b["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"]  # noqa: E731
    assert (limit(treatment), limit(baseline)) == ("768Mi", "512Mi")
    assert apps.original["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"] == "512Mi"
    assert arms["treatment"]["entity"] == "k8s/shop/checkout-api-sdtk8s000"
    assert run(ex.arms_ready(arms)) is True
    assert run(ex.delete_arms(arms)) == ["deleted canary arm shop/checkout-api-sdtk8s000",
                                         "deleted canary arm shop/checkout-api-sdbk8s000"]
    assert "checkout-api" not in apps.deleted  # the original is never deleted


def test_restart_canary_keeps_the_existing_pods_as_control():
    apps = FakeApps()
    ex = K8sDeploymentExecutor(apps)
    c = contract(cid="fc_rst00001", within=300)
    c.actions = [Action(kind=ActionKind.RESTART_DEPLOYMENT, target="checkout-api", namespace="shop")]
    arms = run(ex.create_arms(c, {"0": {}}, "fresh_vs_aged", replicas=2))
    (fresh,) = apps.created
    assert fresh["metadata"]["name"] == "checkout-api-sdtrst000" and fresh["spec"]["replicas"] == 2
    assert arms["control"] == {"name": "checkout-api", "entity": "k8s/shop/checkout-api", "existing": True}
    run(ex.delete_arms(arms))
    assert apps.deleted == ["checkout-api-sdtrst000"]


# ── clone safety: a canary must never clone a workload that would do real work twice ──

def _dep(labels=None, annotations=None, replicas=3, volumes=None, host_network=False, ports=None):
    return {
        "metadata": {"name": "w", "annotations": annotations or {}},
        "spec": {"replicas": replicas, "template": {
            "metadata": {"labels": labels if labels is not None else {"app": "w"}},
            "spec": {"hostNetwork": host_network, "volumes": volumes or [],
                     "containers": [{"name": "c", "ports": ports or []}]}}},
    }


SERVICE = {"spec": {"selector": {"app": "w"}}}


def test_a_traffic_serving_deployment_is_safe_to_clone():
    from backend.harness.causal import clone_blockers

    assert clone_blockers(_dep(), [SERVICE]) == []


def test_a_worker_with_no_service_is_not_cloned_unless_the_operator_vouches():
    from backend.harness.causal import clone_blockers

    (why,) = clone_blockers(_dep(), [{"spec": {"selector": {"app": "other"}}}, {"spec": {}}])
    assert "double-processing" in why and "clone-safe=true" in why
    assert clone_blockers(_dep(annotations={"sniffdog.io/clone-safe": "true"}), []) == []


def test_forbidden_or_stateful_workloads_are_never_cloned_even_when_vouched_for():
    from backend.harness.causal import clone_blockers

    assert clone_blockers(_dep(annotations={"sniffdog.io/clone-safe": "false"}), [SERVICE]) == [
        "annotated sniffdog.io/clone-safe=false"]
    pvc = [{"name": "data", "persistentVolumeClaim": {"claimName": "pgdata"}}]
    vouched = {"sniffdog.io/clone-safe": "true"}
    assert any("pgdata" in r for r in clone_blockers(_dep(volumes=pvc, annotations=vouched), [SERVICE]))
    assert any("hostNetwork" in r for r in clone_blockers(_dep(host_network=True, annotations=vouched), [SERVICE]))
    assert any("hostPort" in r for r in clone_blockers(_dep(ports=[{"hostPort": 80}], annotations=vouched), [SERVICE]))
    assert any("no running replicas" in r for r in clone_blockers(_dep(replicas=0), [SERVICE]))


def test_an_unsafe_workload_falls_back_to_before_after_and_nothing_is_created():
    h, ex, mem, _ = rig("real_fix")
    ex.unsafe_to_clone[("default", "checkout-api")] = ["no Service routes traffic to it, so it is probably a worker"]
    c = add(mem, contract(cid="fc_worker", within=300, sustain=20))
    dry = run(h.execute(c.id, dry_run_only=True))
    assert "before/after (not safe to clone default/checkout-api: no Service routes traffic" in dry.detail

    report = run(h.execute(c.id, approved_by="alice"))
    assert report.evidence is Evidence.CANARY  # honest: plain before/after, not a causal verdict
    assert ex.arms == {}


def test_the_kubernetes_executor_reads_services_and_fails_closed():
    import asyncio

    from backend.harness.executors import K8sDeploymentExecutor

    class Core:
        def __init__(self, items):
            self.items = items

        def list_namespaced_service(self, ns):
            return {"items": self.items}

    apps = FakeApps()
    served = K8sDeploymentExecutor(apps, Core([{"spec": {"selector": {"app": "checkout"}}}]))
    assert asyncio.run(served.clone_blockers("shop", "checkout-api")) == []

    worker = K8sDeploymentExecutor(apps, Core([]))
    assert "double-processing" in asyncio.run(worker.clone_blockers("shop", "checkout-api"))[0]

    blind = K8sDeploymentExecutor(apps, None)  # no Service access: unknown is unsafe
    assert "cannot tell" in asyncio.run(blind.clone_blockers("shop", "checkout-api"))[0]
