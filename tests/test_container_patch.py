"""Container patches applied by the executors: pure patching, the treatment arm, direct apply and rollback."""

import asyncio

import pytest

from backend.harness import Action, ActionKind, K8sDeploymentExecutor
from backend.harness.container_patch import PatchError, apply_container_patch, container_names
from backend.harness.contract import ContainerPatch

from .harness_helpers import contract
from .test_causal_canary import FakeApps


def run(coro):
    return asyncio.run(coro)


def test_patch_sets_and_unsets_env_and_keeps_other_containers():
    spec = {"containers": [{"name": "app", "image": "a:1", "env": [{"name": "OLD", "value": "1"}]},
                           {"name": "sidecar", "image": "s:1"}]}
    out = apply_container_patch(spec, ContainerPatch(container="app", image="a:2", env={"POOL": "20", "OLD": None}))
    app = out["containers"][0]
    assert app["image"] == "a:2" and app["env"] == [{"name": "POOL", "value": "20"}]
    assert out["containers"][1] == {"name": "sidecar", "image": "s:1"}
    assert spec["containers"][0]["image"] == "a:1"  # the input is not mutated


def test_unknown_container_names_the_real_ones():
    with pytest.raises(PatchError, match="it has: app, sidecar"):
        apply_container_patch({"containers": [{"name": "app"}, {"name": "sidecar"}]},
                              ContainerPatch(container="web", image="x:1"))


def test_env_from_secret_refs_are_preserved_when_not_named():
    spec = {"containers": [{"name": "app", "env": [{"name": "DB", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}]}]}
    env = apply_container_patch(spec, ContainerPatch(container="app", env={"X": "1"}))["containers"][0]["env"]
    assert env[0]["name"] == "DB" and "valueFrom" in env[0] and env[1] == {"name": "X", "value": "1"}


def test_resources_merge_key_by_key():
    spec = {"containers": [{"name": "app", "resources": {"limits": {"memory": "512Mi", "cpu": "1"}}}]}
    res = apply_container_patch(spec, ContainerPatch(container="app", resources={"limits": {"memory": "768Mi"}}))
    assert res["containers"][0]["resources"]["limits"] == {"memory": "768Mi", "cpu": "1"}


def test_container_names():
    assert container_names({"spec": {"template": {"spec": {"containers": [{"name": "app"}, {"name": "x"}]}}}}) == ["app", "x"]


def _patch_contract():
    c = contract(cid="fc_patch0001", within=300)
    c.actions = [Action(kind=ActionKind.PATCH_CONTAINER, target="checkout-api", namespace="shop",
                        container_patch=ContainerPatch(container="app", image="shop/checkout:1.5", env={"POOL": "20"}))]
    return c


class PatchingApps(FakeApps):
    def __init__(self):
        super().__init__()
        self.patches = []

    def patch_namespaced_deployment(self, name, ns, body, dry_run=None):
        self.patches.append((body, dry_run))


def test_only_the_treatment_arm_gets_the_patch():
    apps = PatchingApps()
    ex = K8sDeploymentExecutor(apps)
    c = _patch_contract()
    snap = run(ex.snapshot(c.actions[0]))
    run(ex.create_arms(c, {"0": snap}, "two_arm", replicas=1))
    treatment, baseline = apps.created
    image = lambda b: b["spec"]["template"]["spec"]["containers"][0]["image"]  # noqa: E731
    assert (image(treatment), image(baseline)) == ("shop/checkout:1.5", "shop/checkout:1.4")
    assert apps.original["spec"]["template"]["spec"]["containers"][0]["image"] == "shop/checkout:1.4"


def test_direct_apply_and_rollback_restore_the_original_container():
    apps = PatchingApps()
    ex = K8sDeploymentExecutor(apps)
    action = _patch_contract().actions[0]
    snap = run(ex.snapshot(action))
    assert run(ex.apply(action, snap)).ok
    (patch, _), = apps.patches
    assert patch == [{"op": "replace", "path": "/spec/template/spec/containers/0",
                      "value": {"name": "app", "image": "shop/checkout:1.5",
                                "resources": {"limits": {"memory": "512Mi"}},
                                "env": [{"name": "POOL", "value": "20"}]}}]
    assert run(ex.rollback(action, snap)).ok
    undo = apps.patches[-1][0]
    assert undo[0]["value"] == apps.original["spec"]["template"]["spec"]["containers"][0]


def test_apply_to_an_unknown_container_fails_with_the_real_names():
    apps = PatchingApps()
    ex = K8sDeploymentExecutor(apps)
    action = Action(kind=ActionKind.PATCH_CONTAINER, target="checkout-api", namespace="shop",
                    container_patch=ContainerPatch(container="web", image="x:1"))
    result = run(ex.apply(action, run(ex.snapshot(action))))
    assert not result.ok and "it has: app" in result.detail and apps.patches == []


def test_a_fixed_copy_that_never_starts_is_couldnt_tell_and_cleaned_up():
    from backend.harness import Outcome

    from .test_causal_canary import add, rig

    h, ex, mem, _ = rig("real_fix")

    async def never_ready(arms):
        return False

    async def arm_problem(arms):
        return "ImagePullBackOff (registry.invalid/none:0)"

    ex.arms_ready, ex.arm_problem = never_ready, arm_problem
    c = add(mem, contract(cid="fc_nopull", within=300))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.INCONCLUSIVE
    assert "the fixed copy never started: ImagePullBackOff" in report.detail
    assert ex.arms == {} and ex.applied == []


def test_arm_problem_reads_the_waiting_reason_of_treatment_pods():
    class Core:
        def list_namespaced_pod(self, ns, label_selector=None):
            assert "sniffdog.io/arm=treatment" in label_selector
            return {"items": [{"status": {"containerStatuses": [
                {"state": {"waiting": {"reason": "ImagePullBackOff", "message": "Back-off pulling image"}}}]}}]}

    class Apps(PatchingApps):
        def read_namespaced_deployment(self, name, ns):
            return {"spec": {"selector": {"matchLabels": {"app": "checkout", "sniffdog.io/arm": "treatment"}}}}

    ex = K8sDeploymentExecutor(Apps(), Core())
    arms = {"namespace": "shop", "treatment": {"name": "checkout-api-sdt1"}, "control": {"name": "b"}}
    assert run(ex.arm_problem(arms)) == "ImagePullBackOff (Back-off pulling image)"
