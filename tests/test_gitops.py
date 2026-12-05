"""GitOps: verified fixes become PRs, files keep their comments, and Argo self-heal is paused only as needed."""

import asyncio
import json
import subprocess

import httpx
import pytest

from backend.harness import Outcome
from backend.harness.collab import Workspace
from backend.harness.gitops import (
    PAUSE_ANNOTATION,
    ArgoSelfHeal,
    Change,
    GitHubPRs,
    GitOpsConfig,
    GitOpsHook,
    PullRequests,
    WorkloadSource,
    patch_document,
)

from .harness_helpers import contract
from .test_causal_canary import add, rig

VALUES = """\
# checkout service, production
replicaCount: 4   # keep >= 3 for the SLO
image:
  tag: "1.4.2"
resources:
  limits:
    memory: 512Mi  # raised in INC-1201
"""

MANIFEST = """\
---
apiVersion: v1
kind: Service
metadata:
  name: checkout-api
---
# the workload
apiVersion: apps/v1
kind: Deployment
metadata:
  name: checkout-api
spec:
  replicas: 2
  template:
    spec:
      containers:
        - name: app
          image: shop/checkout:1.4
          resources:
            limits:
              memory: 512Mi
"""


def run(coro):
    return asyncio.run(coro)


# ── file edits ──────────────────────────────────────────────────────────────

def test_helm_values_are_edited_in_place_keeping_comments_and_quotes():
    text, diffs = patch_document(VALUES, WorkloadSource(file="v.yaml", format="helm-values"), "checkout-api",
                                 [Change("memory_limit", "640Mi", "app"), Change("replicas", 4)])
    assert diffs == [{"field": "memory_limit", "path": "resources.limits.memory", "old": "512Mi", "new": "640Mi"}]
    assert "memory: 640Mi  # raised in INC-1201" in text
    assert "# checkout service, production" in text and 'tag: "1.4.2"' in text
    assert "replicaCount: 4   # keep >= 3 for the SLO" in text  # unchanged field untouched


def test_unchanged_values_produce_no_edit():
    text, diffs = patch_document(VALUES, WorkloadSource(file="v.yaml", format="helm-values"), "x",
                                 [Change("memory_limit", "512Mi", "app")])
    assert diffs == [] and text == VALUES


def test_manifests_edit_only_the_named_deployment_in_a_multi_document_file():
    text, diffs = patch_document(MANIFEST, WorkloadSource(file="k.yaml"), "checkout-api",
                                 [Change("replicas", 3), Change("memory_limit", "768Mi", "app")])
    assert {d["field"] for d in diffs} == {"replicas", "memory_limit"}
    assert "kind: Service" in text and "# the workload" in text
    assert "replicas: 3" in text and "memory: 768Mi" in text
    with pytest.raises(ValueError):
        patch_document(MANIFEST, WorkloadSource(file="k.yaml"), "nope", [Change("replicas", 3)])


def test_workload_mapping_most_specific_wins():
    cfg = GitOpsConfig(repo="r", workloads={
        "shop/checkout-api": WorkloadSource(file="apps/checkout/values.yaml", format="helm-values"),
        "shop/*": WorkloadSource(file="k8s/shop/{deployment}.yaml"),
        "pay/api-*": WorkloadSource(file="pay/{deployment}.yaml"),
    })
    assert cfg.source_for("shop", "checkout-api").file == "apps/checkout/values.yaml"
    assert cfg.source_for("shop", "cart").file == "k8s/shop/cart.yaml"
    assert cfg.source_for("pay", "api-gw").file == "pay/api-gw.yaml"
    assert cfg.source_for("other", "x") is None


# ── hosting and Argo CD ─────────────────────────────────────────────────────

def test_github_pull_request_shape():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.url.path.endswith("/pulls") and req.method == "POST":
            return httpx.Response(201, json={"html_url": "https://github.com/acme/deploy/pull/7", "number": 7,
                                             "head": {"ref": "sniffdog/fc_1"}})
        if req.url.path.endswith("/pulls/7"):
            return httpx.Response(200, json={"merged": True, "state": "closed"})
        return httpx.Response(200, json={})

    gh = GitHubPRs("t", transport=httpx.MockTransport(handler))
    pr = gh.open("https://github.com/acme/deploy.git", "sniffdog/fc_1", "main", "fix(x): y", "body")
    assert pr["url"].endswith("/pull/7") and pr["repo"] == "acme/deploy"
    assert seen[0][2] == {"title": "fix(x): y", "head": "sniffdog/fc_1", "base": "main", "body": "body"}
    assert seen[1][1].endswith("/issues/7/labels")
    assert gh.state(pr) == "merged"
    assert GitHubPRs.slug("git@github.com:acme/deploy.git") == "acme/deploy"


class FakeArgo:
    def __init__(self, self_heal=True):
        self.app = {"metadata": {"annotations": {}}, "spec": {"syncPolicy": {"automated": {"selfHeal": self_heal}}}}
        self.patches = []

    def get_namespaced_custom_object(self, g, v, ns, plural, name):
        return self.app

    def patch_namespaced_custom_object(self, g, v, ns, plural, name, body):
        self.patches.append(body)
        ann = body.get("metadata", {}).get("annotations", {})
        for k, val in ann.items():
            if val is None:
                self.app["metadata"]["annotations"].pop(k, None)
            else:
                self.app["metadata"]["annotations"][k] = val
        self.app["spec"]["syncPolicy"]["automated"].update(body["spec"]["syncPolicy"]["automated"])


class FakeApps:
    def read_namespaced_deployment(self, name, ns):
        return {"metadata": {"labels": {"app.kubernetes.io/instance": "checkout-prod"}, "annotations": {}}}


def test_self_heal_is_paused_and_restored_only_by_its_owner():
    api = FakeArgo()
    argo = ArgoSelfHeal(api, FakeApps())
    assert argo.find_app("shop", "checkout-api") == "checkout-prod"
    assert argo.pause("checkout-prod", "fc_1") is True
    assert api.app["spec"]["syncPolicy"]["automated"]["selfHeal"] is False
    assert argo.resume("checkout-prod", "fc_other") is False  # someone else's pause: leave it
    assert argo.resume("checkout-prod", "fc_1") is True
    assert api.app["spec"]["syncPolicy"]["automated"]["selfHeal"] is True
    assert PAUSE_ANNOTATION not in api.app["metadata"]["annotations"]
    assert ArgoSelfHeal(FakeArgo(self_heal=False), FakeApps()).pause("checkout-prod", "fc_2") is False


# ── end to end on a real git remote ─────────────────────────────────────────

class RecordingPRs(PullRequests):
    name = "recording"

    def __init__(self):
        self.opened, self.final = [], "open"

    def open(self, repo_url, branch, base, title, body):
        self.opened.append({"branch": branch, "base": base, "title": title, "body": body})
        return {"url": f"https://git.example/pr/{len(self.opened)}", "number": len(self.opened), "state": "open",
                "branch": branch}

    def state(self, pr):
        return self.final


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture()
def remote(tmp_path):
    bare = tmp_path / "deploy.git"
    git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "--quiet", str(bare), str(seed))
    (seed / "apps" / "checkout").mkdir(parents=True)
    (seed / "apps" / "checkout" / "values-prod.yaml").write_text(VALUES, encoding="utf-8")
    git(seed, "add", ".")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "seed")
    git(seed, "push", "--quiet", "origin", "main")
    return bare, tmp_path


def wire(scenario, remote, *, causal=True):
    bare, tmp = remote
    h, ex, mem, events = rig(scenario) if causal else rig(scenario, causal=None)
    ws = Workspace(mem)
    h.subscribe(ws.on_harness_event)
    cfg = GitOpsConfig(repo=str(bare), workloads={
        "default/checkout-api": WorkloadSource(file="apps/checkout/values-prod.yaml", format="helm-values")})
    prs, api = RecordingPRs(), FakeArgo()
    hook = GitOpsHook(cfg, mem, ex, prs=prs, argo=ArgoSelfHeal(api, FakeApps()), workdir=tmp / "work",
                      receipt_fn=ws.issue_receipt)
    h.hooks.append(hook)
    return h, ex, mem, ws, hook, prs, api


def test_a_proven_fix_becomes_a_pull_request_with_its_receipt(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    c = add(mem, contract(cid="fc_gitops1", within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED, report.detail

    (pr,) = prs.opened
    assert pr["branch"] == "sniffdog/fix/fc_gitops1" and pr["base"] == "main"
    assert "memory_limit 512Mi -> 640Mi" in pr["title"] and "causal" in pr["title"]
    receipt = ws.receipt(ws.ensure_user("alice"), c.id)
    assert receipt["integrity"]["chain_sha256"] in pr["body"]  # the PR points at the sealed receipt
    assert "| `resources.limits.memory` | `512Mi` | `640Mi` |" in pr["body"]

    bare, tmp = remote
    pushed = subprocess.run(["git", "show", "sniffdog/fix/fc_gitops1:apps/checkout/values-prod.yaml"], cwd=bare,
                            capture_output=True, text=True, check=True).stdout
    assert "memory: 640Mi  # raised in INC-1201" in pushed and "# checkout service, production" in pushed

    st = mem.get_attempt(c.id).detail["gitops"]
    assert st["state"] == "open" and st["argo_app"] == "checkout-prod" and st["self_heal_paused"] is True
    assert api.app["spec"]["syncPolicy"]["automated"]["selfHeal"] is False  # held until the PR lands

    prs.final = "merged"
    assert run(hook.sync()) == [{"contract_id": c.id, "state": "merged", "note": None}]
    assert api.app["spec"]["syncPolicy"]["automated"]["selfHeal"] is True
    assert mem.get_attempt(c.id).detail["gitops"]["state"] == "merged"


def test_a_closed_pr_restores_self_heal_and_warns(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    c = add(mem, contract(cid="fc_gitops2", within=300, sustain=20))
    run(h.execute(c.id, approved_by="alice"))
    prs.final = "closed"
    (res,) = run(hook.sync())
    assert res["state"] == "closed" and "revert" in res["note"]
    assert api.app["spec"]["syncPolicy"]["automated"]["selfHeal"] is True


def test_a_failed_fix_opens_nothing_and_gives_self_heal_back(remote):
    # before/after verification of a fix that does nothing: refuted and rolled back
    h, ex, mem, ws, hook, prs, api = wire("harmful", remote, causal=False)
    c = add(mem, contract(cid="fc_gitops3", within=60, sustain=10, abort=False))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.REFUTED, report.detail
    assert prs.opened == []
    assert api.app["spec"]["syncPolicy"]["automated"]["selfHeal"] is True
    assert api.patches and api.patches[0]["spec"]["syncPolicy"]["automated"]["selfHeal"] is False  # was paused


def test_if_self_heal_cannot_be_paused_the_change_is_not_applied(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)

    def broken(*a, **k):
        raise RuntimeError("forbidden: applications.argoproj.io")

    api.patch_namespaced_custom_object = broken
    c = add(mem, contract(cid="fc_gitops4", within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.BLOCKED and "self-heal" in report.detail
    assert ex.applied == []  # the canary arms ran, but the real workload was never touched
