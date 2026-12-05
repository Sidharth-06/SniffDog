"""GitOps: a fix proven in the cluster becomes a pull request, so Git stays the source of truth.

The classic failure: an on-call engineer patches a Deployment, Argo CD's self-heal reverts it a few
minutes later, or the next sync silently undoes it. Sniffdog closes that loop:

1. Before promoting a fix to the real workload, pause self-heal on *that* Argo CD Application
   (marked ``sniffdog.io/paused-self-heal: <contract>``), so verification is not undone mid-way.
2. When the fix is confirmed, write the **live, verified** values (replicas, memory limit) into the
   repo file that defines the workload: a Helm values file or a plain manifest, edited in place
   with comments and formatting preserved. Open a PR whose body is the fix receipt and its hash.
3. Refuted or rolled back: restore self-heal at once (Git already has the original values).
4. ``sync()``: PR merged -> restore self-heal (cluster and Git agree); closed unmerged -> restore it
   and warn that Argo will now revert the live change.

Restarts are not declarative, so they need no PR. Configure with ``.sniffdog/gitops.yaml``::

    repo: https://github.com/acme/deploy.git     # or a local path (tests, mirrors)
    base_branch: main
    workloads:
      shop/checkout-api:
        file: apps/checkout/values-prod.yaml
        format: helm-values                      # replicas: replicaCount, memory: resources.limits.memory
      shop/*:
        file: k8s/shop/{deployment}.yaml
        format: manifest
"""

from __future__ import annotations

import asyncio
import fnmatch
import io
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

from .contract import ActionKind, Evidence, FixContract, Outcome

logger = logging.getLogger(__name__)

PAUSE_ANNOTATION = "sniffdog.io/paused-self-heal"


# ── configuration ───────────────────────────────────────────────────────────

@dataclass
class WorkloadSource:
    file: str
    format: str = "manifest"  # manifest | helm-values
    replicas_path: str = "replicaCount"  # helm-values only
    memory_path: str = "resources.limits.memory"  # helm-values only
    container: str | None = None  # manifest: which container (default: the action's or the first)
    paths: dict[str, str] = field(default_factory=dict)  # helm-values: where image / env / resources live


@dataclass
class GitOpsConfig:
    repo: str
    base_branch: str = "main"
    workloads: dict[str, WorkloadSource] = field(default_factory=dict)
    author: str = "Sniffdog <sniffdog@users.noreply.github.com>"

    @classmethod
    def load(cls, path: str | os.PathLike) -> "GitOpsConfig":
        from ruamel.yaml import YAML

        data = YAML(typ="safe").load(Path(path).read_text(encoding="utf-8")) or {}
        workloads = {k: WorkloadSource(**v) for k, v in (data.get("workloads") or {}).items()}
        return cls(repo=data["repo"], base_branch=data.get("base_branch", "main"), workloads=workloads,
                   author=data.get("author", cls.author))

    @classmethod
    def from_env(cls) -> "GitOpsConfig | None":
        path = os.getenv("SNIFFDOG_GITOPS_CONFIG") or ".sniffdog/gitops.yaml"
        return cls.load(path) if Path(path).exists() else None

    def source_for(self, namespace: str, deployment: str) -> WorkloadSource | None:
        """Most specific match wins: ns/name, then ns/*, then name, then glob patterns (shop/checkout-*)."""
        exact = (f"{namespace}/{deployment}", f"{namespace}/*", deployment)
        key = next((k for k in exact if k in self.workloads), None) or next(
            (k for k in self.workloads if fnmatch.fnmatch(f"{namespace}/{deployment}", k)), None)
        if key is None:
            return None
        src = self.workloads[key]
        return WorkloadSource(**{**src.__dict__, "file": src.file.format(namespace=namespace, deployment=deployment)})


# ── what to persist ─────────────────────────────────────────────────────────

@dataclass
class Change:
    field: str  # replicas | memory_limit
    value: Any
    container: str | None = None


def changes_for(contract: FixContract, live: dict) -> list[Change]:
    """The declarative fields this fix touched, at their *live, verified* values.

    ``live`` is the executor's snapshot of the workload after the verdict: {"replicas": n,
    "memory_limits": {container: "640Mi"}} (Kubernetes) or {"replicas": n, "memory_mb": n} (simulated).
    """
    out: list[Change] = []
    for a in contract.actions:
        if a.kind is ActionKind.SCALE_DEPLOYMENT and live.get("replicas") is not None:
            out.append(Change("replicas", int(live["replicas"])))
        elif a.kind is ActionKind.PATCH_MEMORY_LIMIT:
            limits = live.get("memory_limits") or ({"app": f"{live['memory_mb']}Mi"} if "memory_mb" in live else {})
            container = a.params.get("container") or next(iter(limits), None)
            if container and limits.get(container):
                out.append(Change("memory_limit", limits[container], str(container)))
        elif a.kind is ActionKind.PATCH_CONTAINER and a.container_patch is not None:
            out.append(Change("container", a.container_patch, a.container_patch.container))
    return out  # restarts are not declarative: nothing to persist


# ── editing files without destroying them ───────────────────────────────────

def _yaml():
    from ruamel.yaml import YAML

    y = YAML()  # round-trip: comments, ordering, quoting and anchors survive
    y.preserve_quotes = True
    y.width = 4096
    return y


def _set_path(node, dotted: str, value) -> Any:
    keys = dotted.split(".")
    for k in keys[:-1]:
        if k not in node or node[k] is None:
            node[k] = {}
        node = node[k]
    old = node.get(keys[-1])
    node[keys[-1]] = value
    return old


def patch_document(text: str, source: WorkloadSource, deployment: str, changes: list[Change]) -> tuple[str, list[dict]]:
    """(new text, [{field, old, new}]) with formatting preserved; unchanged text when nothing differs."""
    y = _yaml()
    diffs: list[dict] = []
    if source.format == "helm-values":
        doc = y.load(text) or {}
        for ch in changes:
            if ch.field == "container":
                diffs += _helm_container(doc, source, ch.value)
                continue
            path = source.replicas_path if ch.field == "replicas" else source.memory_path
            old = _set_path(doc, path, ch.value)
            if str(old) != str(ch.value):
                diffs.append({"field": ch.field, "path": path, "old": old, "new": ch.value})
        docs = [doc]
    elif source.format == "manifest":
        docs = list(y.load_all(text))
        target = next((d for d in docs if isinstance(d, dict) and d.get("kind") == "Deployment"
                       and (d.get("metadata") or {}).get("name") == deployment), None)
        if target is None:
            raise ValueError(f"no Deployment named {deployment!r} in {source.file}")
        for ch in changes:
            if ch.field == "container":
                containers = target["spec"]["template"]["spec"]["containers"]
                name = ch.container or source.container
                c = next((c for c in containers if c.get("name") == name), None)
                if c is None:
                    raise ValueError(f"no container {name!r} in {deployment} in {source.file}")
                diffs += _manifest_container(c, ch.value)
                continue
            if ch.field == "replicas":
                old = target["spec"].get("replicas")
                target["spec"]["replicas"] = ch.value
                path = "spec.replicas"
            else:
                containers = target["spec"]["template"]["spec"]["containers"]
                name = source.container or ch.container
                c = next((c for c in containers if c.get("name") == name), containers[0])
                old = _set_path(c, "resources.limits.memory", ch.value)
                path = f"containers[{c.get('name')}].resources.limits.memory"
            if str(old) != str(ch.value):
                diffs.append({"field": ch.field, "path": path, "old": old, "new": ch.value})
    else:
        raise ValueError(f"unsupported format {source.format!r} (use manifest or helm-values)")
    if not diffs:
        return text, []
    buf = io.StringIO()
    if source.format == "manifest" and len(docs) > 1:
        y.explicit_start = text.lstrip().startswith("---")
        y.dump_all(docs, buf)
    else:
        y.dump(docs[0], buf)
    return buf.getvalue(), diffs


def _env_edit(env, patch_env: dict, prefix: str) -> tuple[Any, list[dict]]:
    """Apply env changes to a list of {name, value} or to a map, in place; returns (env, diffs)."""
    diffs = []
    if env is None:
        env = []
    for key, value in patch_env.items():
        if isinstance(env, list):
            old = next((e.get("value") for e in env if isinstance(e, dict) and e.get("name") == key), None)
            env[:] = [e for e in env if not (isinstance(e, dict) and e.get("name") == key)]
            if value is not None:
                env.append({"name": key, "value": value})
        else:
            old = env.get(key)
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        if str(old) != str(value):
            diffs.append({"field": "env", "path": f"{prefix}.{key}", "old": old, "new": value})
    return env, diffs


def _manifest_container(c, patch) -> list[dict]:
    name, diffs = c.get("name"), []
    if patch.image and c.get("image") != patch.image:
        diffs.append({"field": "image", "path": f"containers[{name}].image", "old": c.get("image"), "new": patch.image})
        c["image"] = patch.image
    if patch.env:
        env, d = _env_edit(c.get("env"), patch.env, f"containers[{name}].env")
        c["env"] = env
        diffs += d
    for section, values in patch.resources.items():
        for res, qty in values.items():
            old = _set_path(c, f"resources.{section}.{res}", qty)
            if str(old) != str(qty):
                diffs.append({"field": "resources", "path": f"containers[{name}].resources.{section}.{res}",
                              "old": old, "new": qty})
    return diffs


def _helm_path(source: WorkloadSource, key: str) -> str:
    path = source.paths.get(key)
    if not path:
        raise ValueError(f"not written to Git: add paths.{key} to .sniffdog/gitops.yaml for {source.file} "
                         f"(where this chart keeps the container's {key})")
    return path


def _get_path(node, dotted: str):
    for k in dotted.split("."):
        if not isinstance(node, dict) or k not in node:
            return None
        node = node[k]
    return node


def _helm_container(doc, source: WorkloadSource, patch) -> list[dict]:
    diffs = []
    if patch.image:
        path = _helm_path(source, "image")
        value = patch.image
        if path.endswith(".tag"):  # charts that split repository and tag get only the tag
            tail = patch.image.rsplit("/", 1)[-1]
            value = tail.split(":", 1)[1] if ":" in tail else "latest"
        old = _set_path(doc, path, value)
        if str(old) != str(value):
            diffs.append({"field": "image", "path": path, "old": old, "new": value})
    if patch.env:
        path = _helm_path(source, "env")
        env, d = _env_edit(_get_path(doc, path), patch.env, path)
        _set_path(doc, path, env)
        diffs += d
    if any(patch.resources.values()):
        base = _helm_path(source, "resources")
        for section, values in patch.resources.items():
            for res, qty in values.items():
                old = _set_path(doc, f"{base}.{section}.{res}", qty)
                if str(old) != str(qty):
                    diffs.append({"field": "resources", "path": f"{base}.{section}.{res}", "old": old, "new": qty})
    return diffs


# ── git and pull requests ───────────────────────────────────────────────────

class TreeLimit(RuntimeError):
    """Too many fixes have open git trees at once."""


class GitRepo:
    """One clone per GitOps repo under SNIFFDOG_HOME/gitops, and one ``git worktree`` per fix beside it.

    Each fix's change lives on its own branch (``sniffdog/fix/<contract>``) in its own folder, so fixes
    never share a checkout and can be prepared in parallel. Nothing is pushed until a fix is proven.
    """

    def __init__(self, url: str, workdir: str | os.PathLike) -> None:
        self.url, self.dir = url, Path(workdir)
        self.trees = self.dir.parent / f"{self.dir.name}.trees"

    def git(self, *args: str, cwd: Path | None = None) -> str:
        r = subprocess.run(["git", *args], cwd=cwd or self.dir, capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        if r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
        return r.stdout.strip()

    @staticmethod
    def branch(contract_id: str) -> str:
        return f"sniffdog/fix/{contract_id}"

    def tree_path(self, contract_id: str) -> Path:
        return self.trees / contract_id

    def _ensure_clone(self, base: str) -> None:
        if not (self.dir / ".git").exists():
            self.dir.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "--quiet", self.url, str(self.dir)], check=True, capture_output=True)
        self.git("fetch", "--quiet", "origin", base)

    def tree(self, contract_id: str, base: str) -> Path:
        """This fix's own worktree on its own branch, from ``origin/<base>`` (reused if it exists)."""
        path = self.tree_path(contract_id)
        if path.exists():
            return path
        self._ensure_clone(base)
        limit = max(1, int(os.getenv("SNIFFDOG_GITOPS_MAX_TREES", "20")))
        existing = [p for p in self.trees.iterdir() if p.is_dir()] if self.trees.exists() else []
        if len(existing) >= limit:
            raise TreeLimit(f"{len(existing)} fixes already have git trees (SNIFFDOG_GITOPS_MAX_TREES={limit}); "
                            "merge or close their pull requests first")
        self.trees.mkdir(parents=True, exist_ok=True)
        self.git("worktree", "add", "--quiet", "-B", self.branch(contract_id), str(path), f"origin/{base}")
        return path

    def drop(self, contract_id: str) -> None:
        """Remove the fix's tree and local branch: a fix that was not kept leaves nothing behind."""
        path = self.tree_path(contract_id)
        if path.exists():
            try:
                self.git("worktree", "remove", "--force", str(path))
            except RuntimeError:
                shutil.rmtree(path, ignore_errors=True)
                self.git("worktree", "prune")
        if (self.dir / ".git").exists():
            try:
                self.git("branch", "-D", self.branch(contract_id))
            except RuntimeError:
                pass  # never created, or already gone

    def prune(self) -> list[str]:
        """Forget trees whose folders are gone; returns the trees that remain."""
        if (self.dir / ".git").exists():
            self.git("worktree", "prune")
        return sorted(p.name for p in self.trees.iterdir() if p.is_dir()) if self.trees.exists() else []

    def commit_in(self, contract_id: str, files: list[str], message: str, author: str,
                  trailers: dict[str, str]) -> str:
        path = self.tree_path(contract_id)
        self.git("add", *files, cwd=path)
        body = message + "\n\n" + "\n".join(f"{k}: {v}" for k, v in trailers.items())
        self.git("-c", f"user.name={author.split(' <')[0]}", "-c", f"user.email={author.split('<')[-1].rstrip('>')}",
                 "commit", "--quiet", "-m", body, cwd=path)
        return self.git("rev-parse", "HEAD", cwd=path)

    def add_trailers(self, contract_id: str, trailers: dict[str, str]) -> str:
        """Amend the fix's commit with more trailers (verdict, receipt) before it is pushed."""
        path = self.tree_path(contract_id)
        msg = self.git("log", "-1", "--format=%B", cwd=path)
        lines = [ln for ln in msg.splitlines() if ln.split(":", 1)[0] not in trailers]
        body = "\n".join(lines).rstrip() + "\n" + "\n".join(f"{k}: {v}" for k, v in trailers.items())
        # the commit's own author signs the amendment: a server or CI runner often has no git identity
        name, email = self.git("log", "-1", "--format=%an%n%ae", cwd=path).splitlines()[:2]
        self.git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "--quiet", "--amend", "-m", body,
                 cwd=path)
        return self.git("rev-parse", "HEAD", cwd=path)

    def push(self, contract_id: str) -> None:
        self.git("push", "--quiet", "--force-with-lease", "-u", "origin", self.branch(contract_id),
                 cwd=self.tree_path(contract_id))

    def diff(self, contract_id: str) -> str:
        return self.git("show", "--format=", "HEAD", cwd=self.tree_path(contract_id))


class PullRequests:
    """No hosting API configured: the branch is pushed and the PR is opened by a person."""

    name = "none"

    def open(self, repo_url: str, branch: str, base: str, title: str, body: str) -> dict:
        return {"url": None, "number": None, "state": "branch_pushed", "branch": branch,
                "note": f"branch {branch} pushed; open a pull request into {base}"}

    def state(self, pr: dict) -> str:
        return pr.get("state", "branch_pushed")


class GitHubPRs(PullRequests):
    name = "github"

    def __init__(self, token: str, api: str = "https://api.github.com",
                 transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(base_url=api, timeout=20, transport=transport, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})

    @staticmethod
    def slug(repo_url: str) -> str:
        m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", repo_url)
        if not m:
            raise ValueError(f"not a GitHub repository URL: {repo_url}")
        return m.group(1)

    def open(self, repo_url: str, branch: str, base: str, title: str, body: str) -> dict:
        slug = self.slug(repo_url)
        r = self._http.post(f"/repos/{slug}/pulls", json={"title": title, "head": branch, "base": base, "body": body})
        if r.status_code == 422 and "already exists" in r.text:  # re-run of the same fix: reuse the PR
            existing = self._http.get(f"/repos/{slug}/pulls",
                                      params={"head": f"{slug.split('/')[0]}:{branch}", "state": "open"}).json()
            if existing:
                return self._view(existing[0], slug)
        r.raise_for_status()
        pr = self._view(r.json(), slug)
        self._http.post(f"/repos/{slug}/issues/{pr['number']}/labels", json={"labels": ["sniffdog"]})
        return pr

    def state(self, pr: dict) -> str:
        data = self._http.get(f"/repos/{pr['repo']}/pulls/{pr['number']}").json()
        return "merged" if data.get("merged") else data.get("state", "open")

    @staticmethod
    def _view(data: dict, slug: str) -> dict:
        return {"url": data["html_url"], "number": data["number"], "state": "open", "repo": slug,
                "branch": data["head"]["ref"]}


# ── Argo CD self-heal ───────────────────────────────────────────────────────

class ArgoSelfHeal:
    """Pause/resume self-heal on the one Application that owns a workload (CustomObjects API)."""

    group, version, plural = "argoproj.io", "v1alpha1", "applications"

    def __init__(self, custom_api, apps_api, namespace: str = "argocd") -> None:
        self._custom, self._apps, self.namespace = custom_api, apps_api, namespace

    def find_app(self, namespace: str, deployment: str) -> str | None:
        dep = self._apps.read_namespaced_deployment(deployment, namespace)
        meta = dep["metadata"] if isinstance(dep, dict) else {"annotations": dep.metadata.annotations,
                                                               "labels": dep.metadata.labels}
        tracking = (meta.get("annotations") or {}).get("argocd.argoproj.io/tracking-id")
        if tracking:  # annotation tracking: "<app>:<group>/<kind>:<ns>/<name>"
            return tracking.split(":", 1)[0]
        return (meta.get("labels") or {}).get("app.kubernetes.io/instance")  # label tracking (Argo default)

    def _get(self, app: str) -> dict:
        return self._custom.get_namespaced_custom_object(self.group, self.version, self.namespace, self.plural, app)

    def _patch(self, app: str, body: dict) -> None:
        self._custom.patch_namespaced_custom_object(self.group, self.version, self.namespace, self.plural, app, body)

    def pause(self, app: str, contract_id: str) -> bool:
        """True when Sniffdog paused it; False when self-heal was not on (nothing to undo later)."""
        automated = ((self._get(app).get("spec") or {}).get("syncPolicy") or {}).get("automated") or {}
        if not automated.get("selfHeal"):
            return False
        self._patch(app, {"metadata": {"annotations": {PAUSE_ANNOTATION: contract_id}},
                          "spec": {"syncPolicy": {"automated": {"selfHeal": False}}}})
        return True

    def resume(self, app: str, contract_id: str) -> bool:
        """Restore self-heal only if *this* contract paused it (never undo someone else's choice)."""
        annotations = (self._get(app).get("metadata") or {}).get("annotations") or {}
        if annotations.get(PAUSE_ANNOTATION) != contract_id:
            return False
        self._patch(app, {"metadata": {"annotations": {PAUSE_ANNOTATION: None}},
                          "spec": {"syncPolicy": {"automated": {"selfHeal": True}}}})
        return True


# ── the harness hook ────────────────────────────────────────────────────────

class GitOpsHook:
    """Plugged into FixHarness.hooks. State lives in fix memory under the attempt's ``gitops`` key."""

    def __init__(self, config: GitOpsConfig, memory, executor, *, prs: PullRequests | None = None,
                 argo: ArgoSelfHeal | None = None, workdir: str | os.PathLike | None = None,
                 receipt_fn: Callable[[str], dict] | None = None) -> None:
        self.config, self.memory, self.executor = config, memory, executor
        self.prs = prs or PullRequests()
        self.argo = argo
        home = Path(os.getenv("SNIFFDOG_HOME", Path.home() / ".sniffdog"))
        self.repo = GitRepo(config.repo, workdir or home / "gitops" / re.sub(r"[^A-Za-z0-9._-]+", "_", config.repo)[-80:])
        self.receipt_fn = receipt_fn

    @staticmethod
    def _workload(contract: FixContract):
        a = next((a for a in contract.actions if a.kind is not ActionKind.NOTIFY and a.kind is not ActionKind.MANUAL),
                 None)
        return (a.namespace, a.target, a) if a else (None, None, None)

    def _state(self, cid: str) -> dict:
        att = self.memory.get_attempt(cid)
        return dict((att.detail or {}).get("gitops") or {}) if att else {}

    def _save(self, cid: str, **values) -> dict:
        state = {**self._state(cid), **values}
        self.memory.annotate(cid, "gitops", state)
        return state

    async def before_apply(self, contract: FixContract) -> str | None:
        ns, dep, _ = self._workload(contract)
        if not dep or self.argo is None or self.config.source_for(ns, dep) is None:
            return None
        try:
            app = await asyncio.to_thread(self.argo.find_app, ns, dep)
            if app is None:
                return None
            paused = await asyncio.to_thread(self.argo.pause, app, contract.id)
            self._save(contract.id, argo_app=app, self_heal_paused=paused)
            return None
        except Exception as exc:
            return f"could not pause Argo CD self-heal for {ns}/{dep} ({exc}); it would revert the change mid-verification"

    async def after_verdict(self, contract: FixContract, outcome: Outcome, evidence: Evidence, detail: str):
        ns, dep, action = self._workload(contract)
        source = self.config.source_for(ns, dep) if dep else None
        if source is None:
            return None
        state = self._state(contract.id)
        if outcome is not Outcome.CONFIRMED:
            await asyncio.to_thread(self.repo.drop, contract.id)  # a fix that was not kept leaves no tree
            if state.get("self_heal_paused"):
                await self._resume(contract.id, state)
                return {"type": "gitops", "content": f"self-heal restored on {state['argo_app']} (fix not kept)"}
            return None
        if contract.source == "agent":
            # proven on a copy: seal the verdict into its commit, but push only when a person promotes it
            if state.get("branch"):
                await asyncio.to_thread(self.repo.add_trailers, contract.id, self._verdict_trailers(contract))
                self._save(contract.id, state="proven")
                return {"type": "gitops", "content": f"proven; {state['branch']} is ready for promotion"}
            return None
        live = await self.executor.snapshot(action)
        changes = changes_for(contract, live)
        if not changes:  # e.g. a restart
            if state.get("self_heal_paused"):
                await self._resume(contract.id, state)
            self._save(contract.id, state="nothing_to_persist")
            return None
        pr = await asyncio.to_thread(self._open_pr, contract, source, dep, changes, evidence)
        self._save(contract.id, **pr)
        if pr.get("state") == "no_change" and state.get("self_heal_paused"):
            await self._resume(contract.id, state)
        return {"type": "gitops", "content": pr.get("url") or pr.get("note") or pr.get("state"), "pr": pr.get("url")}

    def _write_in_tree(self, contract: FixContract, source: WorkloadSource, dep: str,
                       changes: list[Change]) -> list[dict]:
        """Edit the workload's file in this fix's own tree; [] (and no tree left) when Git already agrees."""
        tree = self.repo.tree(contract.id, self.config.base_branch)
        path = tree / source.file
        try:
            new_text, diffs = patch_document(path.read_text(encoding="utf-8"), source, dep, changes)
        except Exception:
            self.repo.drop(contract.id)
            raise
        if not diffs:
            self.repo.drop(contract.id)
            return []
        path.write_text(new_text, encoding="utf-8")
        return diffs

    def _verdict_trailers(self, contract: FixContract) -> dict[str, str]:
        receipt = self.receipt_fn(contract.id) if self.receipt_fn else None
        trailers = {"Sniffdog-Verdict": "proven"}
        if receipt:
            trailers["Sniffdog-Receipt"] = str((receipt.get("integrity") or {}).get("chain_sha256", ""))
        return trailers

    def _open_pr(self, contract: FixContract, source: WorkloadSource, dep: str, changes: list[Change],
                 evidence: Evidence) -> dict:
        diffs = self._write_in_tree(contract, source, dep, changes)
        if not diffs:
            return {"state": "no_change", "file": source.file, "note": "Git already has the verified values"}
        what = ", ".join(f"{d['field']} {d['old']} -> {d['new']}" for d in diffs)
        receipt = self.receipt_fn(contract.id) if self.receipt_fn else None
        title = f"fix({dep}): {what} [sniffdog {contract.id}, {evidence.value}]"
        commit = self.repo.commit_in(contract.id, [source.file], f"{title}\n\n{contract.hypothesis}",
                                     self.config.author, {"Sniffdog-Contract": contract.id,
                                                          **self._verdict_trailers(contract)})
        self.repo.push(contract.id)
        branch = self.repo.branch(contract.id)
        pr = self.prs.open(self.config.repo, branch, self.config.base_branch, title,
                           self._body(contract, diffs, evidence, receipt))
        return {**pr, "file": source.file, "diffs": diffs, "commit": commit, "branch": branch}

    # ── another agent's fix: committed at submission, pushed only when a person promotes it ──────

    def manages(self, contract: FixContract) -> bool:
        ns, dep, _ = self._workload(contract)
        return bool(dep) and self.config.source_for(ns, dep) is not None

    async def prepare_fix(self, contract: FixContract) -> dict | None:
        """Write the agent's change into its own tree and commit it, so the approval card shows the exact diff."""
        ns, dep, _ = self._workload(contract)
        source = self.config.source_for(ns, dep) if dep else None
        if source is None:
            return None
        changes = changes_for(contract, {})
        try:
            diffs = await asyncio.to_thread(self._write_in_tree, contract, source, dep, changes)
        except (ValueError, TreeLimit) as exc:
            self._save(contract.id, state="not_written", note=str(exc))
            return {"state": "not_written", "note": str(exc)}
        if not diffs:
            self._save(contract.id, state="no_change", note="Git already has this change")
            return {"state": "no_change", "note": "Git already has this change"}
        what = ", ".join(f"{d['field']} {d['old']} -> {d['new']}" for d in diffs)
        commit = await asyncio.to_thread(
            self.repo.commit_in, contract.id, [source.file],
            f"fix({dep}): {what} [{contract.source_ref}, sniffdog {contract.id}]\n\n{contract.hypothesis}",
            self.config.author, {"Sniffdog-Contract": contract.id, "Sniffdog-Agent": contract.source_ref})
        branch = self.repo.branch(contract.id)
        self._save(contract.id, state="committed", branch=branch, file=source.file, diffs=diffs, commit=commit)
        return {"state": "committed", "branch": branch, "file": source.file, "diffs": diffs,
                "diff": await asyncio.to_thread(self.repo.diff, contract.id)}

    def diff_for(self, contract_id: str) -> str:
        return self.repo.diff(contract_id)

    async def promote(self, contract: FixContract) -> dict:
        """Push the proven fix's branch and open its pull request (production changes when it is merged)."""
        state = self._state(contract.id)
        if not state.get("branch"):
            raise ValueError(state.get("note") or "this fix has no git tree to promote")
        await asyncio.to_thread(self.repo.push, contract.id)
        receipt = self.receipt_fn(contract.id) if self.receipt_fn else None
        what = ", ".join(f"{d['field']} {d['old']} -> {d['new']}" for d in state.get("diffs", []))
        _, dep, _ = self._workload(contract)
        title = f"fix({dep}): {what} [{contract.source_ref}, proven by sniffdog {contract.id}]"
        pr = await asyncio.to_thread(self.prs.open, self.config.repo, state["branch"], self.config.base_branch,
                                     title, self._body(contract, state.get("diffs", []), Evidence.CAUSAL, receipt))
        return self._save(contract.id, **{**pr, "branch": state["branch"]})

    @staticmethod
    def _body(contract: FixContract, diffs: list[dict], evidence: Evidence, receipt: dict | None) -> str:
        from .receipts import render_markdown

        lines = ["This change was **verified in the cluster before this PR was opened** "
                 f"(evidence: `{evidence.value}`). Merging makes Git match what is running.", "",
                 "| field | in Git | verified live |", "|---|---|---|"]
        lines += [f"| `{d['path']}` | `{d['old']}` | `{d['new']}` |" for d in diffs]
        if receipt:
            integ = receipt.get("integrity") or {}
            lines += ["", f"Receipt #{integ.get('seq')} · chain `{integ.get('chain_sha256')}` · verify with "
                      f"`sniffdog verify`", "", "<details><summary>Fix receipt</summary>", "",
                      render_markdown(receipt), "</details>"]
        lines += ["", "Argo CD self-heal on this app was paused by Sniffdog to keep the verified change; it is "
                  "restored when this PR is merged or closed."]
        return "\n".join(lines)

    async def _resume(self, cid: str, state: dict) -> None:
        if self.argo and state.get("argo_app"):
            await asyncio.to_thread(self.argo.resume, state["argo_app"], cid)
            self._save(cid, self_heal_paused=False)

    async def sync(self) -> list[dict]:
        """Follow open PRs: merged or closed -> restore self-heal and record the final state."""
        out = []
        for att in self.memory.list_attempts(statuses=["finished"], limit=500):
            st = (att.detail or {}).get("gitops") or {}
            if st.get("state") != "open":
                continue
            now = await asyncio.to_thread(self.prs.state, st)
            if now in ("merged", "closed"):
                if st.get("self_heal_paused"):
                    await self._resume(att.contract.id, st)
                note = None if now == "merged" else "PR closed unmerged: Argo CD will revert the live change"
                self._save(att.contract.id, state=now, note=note)
                await asyncio.to_thread(self.repo.drop, att.contract.id)  # its tree has done its job
                out.append({"contract_id": att.contract.id, "state": now, "note": note})
        return out


def hook_from_env(memory, executor, receipt_fn=None) -> GitOpsHook | None:
    config = GitOpsConfig.from_env()
    if config is None:
        return None
    token = os.getenv("SNIFFDOG_GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN")
    prs = GitHubPRs(token) if token and "github.com" in config.repo else PullRequests()
    argo = None
    if os.getenv("SNIFFDOG_ARGOCD", "auto").lower() != "off":
        try:
            from kubernetes import client, config as kc

            kc.load_kube_config(context=os.getenv("SNIFFDOG_KUBE_CONTEXT") or None)
            argo = ArgoSelfHeal(client.CustomObjectsApi(), client.AppsV1Api(),
                                os.getenv("SNIFFDOG_ARGOCD_NAMESPACE", "argocd"))
        except Exception as exc:
            logger.info("Argo CD integration off: %s", exc)
    hook = GitOpsHook(config, memory, executor, prs=prs, argo=argo, receipt_fn=receipt_fn)
    try:
        hook.repo.prune()  # trees whose folders were removed while Sniffdog was down
    except Exception as exc:
        logger.info("could not prune git trees: %s", exc)
    return hook
