"""GitOps against a real Argo CD (its CRD and Application objects) and a real git remote.

Skipped unless the kind cluster has Argo CD installed:

    kubectl create ns argocd
    kubectl apply -n argocd --server-side -f https://raw.githubusercontent.com/argoproj/argo-cd/v2.13.3/manifests/install.yaml

The remote is a local bare repository (so no GitHub account is needed); pull requests use an in-memory
provider. What is real: the Application CR schema, label tracking, the self-heal pause/restore patches,
the ruamel edit of a manifest, the branch commit and push, and the full harness run that triggers them.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
import uuid

import pytest

from backend.harness import Action, ActionKind, Comparator, Evidence, Expectation, FixHarness, FixMemory, Outcome
from backend.harness import K8sDeploymentExecutor
from backend.harness.gitops import (
    ArgoSelfHeal,
    GitHubPRs,  # noqa: F401  (documents the real provider this stands in for)
    GitOpsConfig,
    GitOpsHook,
    PullRequests,
    WorkloadSource,
)
from tests.integration.test_k8s_cluster import (  # noqa: F401  (cluster is a fixture)
    ClusterMetrics,
    _contract,
    _register,
    _run,
    cluster,
)

kubernetes = pytest.importorskip("kubernetes")
from kubernetes import client  # noqa: E402
from kubernetes.client.rest import ApiException  # noqa: E402

ARGO_NS = "argocd"

MANIFEST = """\
# managed by Argo CD
apiVersion: apps/v1
kind: Deployment
metadata:
  name: leaky
spec:
  replicas: 2  # keep in sync with the HPA floor
  template:
    spec:
      containers:
        - name: app
          image: registry.k8s.io/pause:3.10
          resources:
            limits:
              memory: 64Mi
"""


class FakePRs(PullRequests):
    def __init__(self):
        self.opened, self.status = [], "open"

    def open(self, repo_url, branch, base, title, body):
        self.opened.append({"branch": branch, "base": base, "title": title, "body": body})
        return {"state": "open", "url": f"https://example.invalid/pr/{len(self.opened)}", "number": len(self.opened)}

    def state(self, pr):
        return self.status


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True,
                          encoding="utf-8").stdout.strip()


@pytest.fixture()
def argo_app(cluster):
    apps, ns = cluster
    api = client.CustomObjectsApi()
    try:
        client.ApiextensionsV1Api().read_custom_resource_definition("applications.argoproj.io")
    except ApiException:
        pytest.skip("Argo CD is not installed on the cluster")
    name = f"leaky-{uuid.uuid4().hex[:6]}"
    app = {
        "apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
        "metadata": {"name": name, "namespace": ARGO_NS},
        "spec": {
            "project": "default",
            "source": {"repoURL": "https://example.invalid/none.git", "path": ".", "targetRevision": "HEAD"},
            "destination": {"server": "https://kubernetes.default.svc", "namespace": ns},
            "syncPolicy": {"automated": {"selfHeal": True, "prune": True}},
        },
    }
    api.create_namespaced_custom_object("argoproj.io", "v1alpha1", ARGO_NS, "applications", app)
    # label tracking: the Application owns the Deployment
    apps.patch_namespaced_deployment("leaky", ns, {"metadata": {"labels": {"app.kubernetes.io/instance": name}}})
    try:
        yield name
    finally:
        try:
            api.delete_namespaced_custom_object("argoproj.io", "v1alpha1", ARGO_NS, "applications", name)
        except ApiException:
            pass


def _self_heal(name) -> bool:
    app = client.CustomObjectsApi().get_namespaced_custom_object(
        "argoproj.io", "v1alpha1", ARGO_NS, "applications", name)
    return bool(app["spec"]["syncPolicy"]["automated"].get("selfHeal"))


def test_confirmed_fix_pauses_self_heal_opens_a_branch_and_restores_on_merge(cluster, argo_app, tmp_path):
    apps, ns = cluster
    remote, seed = tmp_path / "remote.git", tmp_path / "seed"
    subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "init", "--quiet", "-b", "main", str(seed)], check=True)
    (seed / "deploy").mkdir()
    (seed / "deploy" / "leaky.yaml").write_text(MANIFEST, encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "seed")
    _git(seed, "push", "--quiet", str(remote), "main")

    memory = FixMemory(tmp_path / "mem.sqlite3")
    harness = FixHarness(memory, [], ClusterMetrics(apps, ns), K8sDeploymentExecutor(apps),
                         poll_interval=2.0, checkpoint_path=str(tmp_path / "ckpt.sqlite3"))
    harness.policy.allowed_namespaces = None
    prs = FakePRs()
    config = GitOpsConfig(repo=str(remote), workloads={
        f"{ns}/leaky": WorkloadSource(file="deploy/leaky.yaml", format="manifest")})
    hook = GitOpsHook(config, memory, harness.executor, prs=prs,
                      argo=ArgoSelfHeal(client.CustomObjectsApi(), client.AppsV1Api(), ARGO_NS),
                      workdir=tmp_path / "work")
    harness.hooks.append(hook)

    contract = _contract(
        ns,
        actions=[Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="leaky", namespace=ns,
                        params={"increase_pct": 50})],
        expectations=[Expectation(metric="memory_limit_mi", comparator=Comparator.RISE_PCT, value=20,
                                  within_seconds=60, sustain_seconds=0)],
    )
    _register(memory, contract)
    assert _self_heal(argo_app) is True

    report = asyncio.run(_run(harness, contract))
    assert report.outcome is Outcome.CONFIRMED, report.detail
    assert report.evidence is Evidence.CANARY

    # Argo CD would have reverted the live change: Sniffdog paused self-heal on exactly this Application
    assert _self_heal(argo_app) is False
    assert prs.opened and prs.opened[0]["base"] == "main"
    assert "96Mi" in prs.opened[0]["body"] and "64Mi" in prs.opened[0]["body"]

    # the branch exists on the remote with a minimal, comment-preserving edit
    branch = prs.opened[0]["branch"]
    edited = _git(remote, "show", f"{branch}:deploy/leaky.yaml")
    assert "memory: 96Mi" in edited
    assert "# keep in sync with the HPA floor" in edited and "# managed by Argo CD" in edited
    assert _git(remote, "show", "main:deploy/leaky.yaml") == MANIFEST.strip()  # main is untouched

    # PR merged -> the follower restores self-heal
    prs.status = "merged"
    done = asyncio.run(hook.sync())
    assert done and done[0]["state"] == "merged"
    assert _self_heal(argo_app) is True


def test_a_refuted_fix_leaves_self_heal_on_and_opens_no_branch(cluster, argo_app, tmp_path):
    apps, ns = cluster
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(remote)], check=True)
    memory = FixMemory(tmp_path / "mem.sqlite3")
    harness = FixHarness(memory, [], ClusterMetrics(apps, ns), K8sDeploymentExecutor(apps),
                         poll_interval=2.0, checkpoint_path=str(tmp_path / "ckpt.sqlite3"))
    harness.policy.allowed_namespaces = None
    prs = FakePRs()
    config = GitOpsConfig(repo=str(remote), workloads={
        f"{ns}/leaky": WorkloadSource(file="deploy/leaky.yaml")})
    harness.hooks.append(GitOpsHook(config, memory, harness.executor, prs=prs,
                                    argo=ArgoSelfHeal(client.CustomObjectsApi(), client.AppsV1Api(), ARGO_NS),
                                    workdir=tmp_path / "work"))
    contract = _contract(
        ns,
        actions=[Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="leaky", namespace=ns,
                        params={"increase_pct": 50})],
        # the memory limit will not rise by 500%: refuted, rolled back
        expectations=[Expectation(metric="memory_limit_mi", comparator=Comparator.RISE_PCT, value=500,
                                  within_seconds=10, sustain_seconds=0)],
    )
    _register(memory, contract)
    report = asyncio.run(_run(harness, contract))
    assert report.outcome is not Outcome.CONFIRMED
    assert prs.opened == []
    assert _self_heal(argo_app) is True  # restored: this contract paused it, so this contract resumes it
