"""Every fix gets its own git worktree and branch: parallel-safe, auditable, nothing pushed until proven."""

import subprocess

import pytest

from backend.harness import Outcome
from backend.harness.contract import ContainerPatch
from backend.harness.gitops import Change, TreeLimit, WorkloadSource, patch_document
from backend.harness.referee import Claim, Referee, Submission

from .harness_helpers import contract
from .test_causal_canary import add
from .test_gitops import MANIFEST, VALUES, remote, run, wire  # noqa: F401  (remote is a fixture)


def show(bare, ref):
    r = subprocess.run(["git", "log", "-1", "--format=%B", ref], cwd=bare, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def test_two_fixes_get_two_trees_and_two_branches(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    a, b = hook.repo.tree("fc_a", "main"), hook.repo.tree("fc_b", "main")
    assert a != b and a.name == "fc_a" and b.name == "fc_b"
    (a / "apps/checkout/values-prod.yaml").write_text(VALUES.replace("4", "5", 1), encoding="utf-8")
    (b / "apps/checkout/values-prod.yaml").write_text(VALUES.replace("512Mi", "640Mi"), encoding="utf-8")
    sa = hook.repo.commit_in("fc_a", ["apps/checkout/values-prod.yaml"], "a", "T <t@t>", {"Sniffdog-Contract": "fc_a"})
    sb = hook.repo.commit_in("fc_b", ["apps/checkout/values-prod.yaml"], "b", "T <t@t>", {"Sniffdog-Contract": "fc_b"})
    assert sa != sb
    assert "replicaCount: 4" in (b / "apps/checkout/values-prod.yaml").read_text(encoding="utf-8")  # untouched by a
    hook.repo.drop("fc_a")
    assert not a.exists() and b.exists()


def test_a_proven_fix_pushes_its_own_branch_with_trailers_and_the_tree_goes_after_merge(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    c = add(mem, contract(cid="fc_tree1", within=300, sustain=20))
    assert run(h.execute(c.id, approved_by="alice")).outcome is Outcome.CONFIRMED
    (pr,) = prs.opened
    assert pr["branch"] == "sniffdog/fix/fc_tree1"
    bare, _ = remote
    msg = show(bare, "sniffdog/fix/fc_tree1")
    assert "Sniffdog-Contract: fc_tree1" in msg and "Sniffdog-Verdict: proven" in msg and "Sniffdog-Receipt: " in msg
    tree = hook.repo.tree_path("fc_tree1")
    assert tree.exists()
    prs.final = "merged"
    run(hook.sync())
    assert not tree.exists()


def test_a_refuted_fix_leaves_no_tree_and_no_remote_branch(remote):
    h, ex, mem, ws, hook, prs, api = wire("harmful", remote, causal=False)
    c = add(mem, contract(cid="fc_tree2", within=60, sustain=10, abort=False))
    assert run(h.execute(c.id, approved_by="alice")).outcome is Outcome.REFUTED
    bare, _ = remote
    assert show(bare, "sniffdog/fix/fc_tree2") is None and not hook.repo.tree_path("fc_tree2").exists()


def test_the_tree_limit_is_enforced_with_a_clear_message(remote, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_GITOPS_MAX_TREES", "1")
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    hook.repo.tree("fc_one", "main")
    with pytest.raises(TreeLimit, match="SNIFFDOG_GITOPS_MAX_TREES"):
        hook.repo.tree("fc_two", "main")


def test_container_patches_edit_manifests_in_place():
    src = WorkloadSource(file="k8s/checkout.yaml", format="manifest")
    patch = ContainerPatch(container="app", image="shop/checkout:1.5", env={"POOL": "20"},
                           resources={"limits": {"memory": "768Mi"}})
    text, diffs = patch_document(MANIFEST, src, "checkout-api", [Change("container", patch, "app")])
    assert "image: shop/checkout:1.5" in text and "memory: 768Mi" in text and "name: POOL" in text
    assert "# the workload" in text and "kind: Service" in text
    assert {d["path"] for d in diffs} >= {"containers[app].image", "containers[app].env.POOL",
                                          "containers[app].resources.limits.memory"}


def test_helm_values_need_a_configured_path_for_images():
    patch = ContainerPatch(container="app", image="shop/checkout:1.5")
    with pytest.raises(ValueError, match="add paths.image"):
        patch_document(VALUES, WorkloadSource(file="v.yaml", format="helm-values"), "checkout-api",
                       [Change("container", patch, "app")])
    text, _ = patch_document(VALUES, WorkloadSource(file="v.yaml", format="helm-values", paths={"image": "image.tag"}),
                             "checkout-api", [Change("container", patch, "app")])
    assert 'tag: "1.5"' in text or "tag: '1.5'" in text or "tag: 1.5" in text


def test_an_agent_fix_is_committed_at_submission_and_pushed_only_on_promotion(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    hook.config.workloads["default/checkout-api"].paths = {"image": "image.tag", "resources": "resources"}
    agent, _ = ws.create_agent("bits")
    ref = Referee(h, workspace=ws)
    s = run(ref.submit(Submission(
        workload={"namespace": "default", "deployment": "checkout-api"},
        change=[ContainerPatch(container="app", resources={"limits": {"memory": "768Mi"}})],
        claim=Claim(metric="memory_usage", direction="down")), agent))
    assert "768Mi" in s["git"]["diff"] and s["git"]["branch"] == f"sniffdog/fix/{s['contract_id']}"
    bare, _ = remote
    assert show(bare, s["git"]["branch"]) is None  # nothing pushed before proof
    assert run(ref.approve(s["submission_id"], by="alice"))["outcome"] == "confirmed"
    assert show(bare, s["git"]["branch"]) is None and prs.opened == []  # proven, but not promoted yet
    p = run(ref.promote(s["submission_id"], approved_by="alice"))
    assert p["promotion"] == "pr_opened" and p["production_touched"] is False and ex.applied == []
    msg = show(bare, s["git"]["branch"])
    assert "Sniffdog-Agent: agent:bits" in msg and "Sniffdog-Verdict: proven" in msg


def test_stale_trees_are_pruned(remote):
    import shutil

    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    path = hook.repo.tree("fc_stale", "main")
    shutil.rmtree(path)
    assert hook.repo.prune() == []
    assert "fc_stale" not in hook.repo.git("worktree", "list")
    hook.repo.tree("fc_stale", "main")  # the same fix can get a fresh tree again


def test_stamping_the_verdict_works_on_a_machine_with_no_git_identity(remote, monkeypatch, tmp_path):
    """Servers, containers and CI runners often have no user.name/user.email: the verdict must still land."""
    empty = tmp_path / "gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("EMAIL", "")
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    tree = hook.repo.tree("fc_noid", "main")
    (tree / "apps/checkout/values-prod.yaml").write_text(VALUES.replace("512Mi", "640Mi"), encoding="utf-8")
    hook.repo.commit_in("fc_noid", ["apps/checkout/values-prod.yaml"], "raise memory", "Sniffdog <bot@sniffdog.dev>",
                        {"Sniffdog-Contract": "fc_noid"})
    hook.repo.add_trailers("fc_noid", {"Sniffdog-Verdict": "proven"})
    who = hook.repo.git("log", "-1", "--format=%an <%ae> | %cn <%ce>", cwd=tree)
    assert who == "Sniffdog <bot@sniffdog.dev> | Sniffdog <bot@sniffdog.dev>"
    assert "Sniffdog-Verdict: proven" in hook.repo.git("log", "-1", "--format=%B", cwd=tree)
