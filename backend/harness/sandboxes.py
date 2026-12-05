"""The agent sandbox: a virtual cluster with walls, a copy of one workload, and a way out through the referee.

An agent may do anything inside the sandbox. What it changed comes out as a referee submission, which a person
approves before it is tested on live traffic. This module is pure: it builds API bodies (camelCase dicts), the
diff between the sandbox and the original, and the records kept on this machine. Talking to the cluster and to
the vcluster CLI happens in ``sniffdog.sandbox_cli``.
"""

from __future__ import annotations

import copy
import datetime as _dt
import json
import os
import re
import secrets
import time
from pathlib import Path

SANDBOX_LABEL = "sniffdog.io/sandbox"
EXPIRES = "sniffdog.io/expires"
MANAGED = {"app.kubernetes.io/managed-by": "sniffdog"}
PLACEHOLDER = "sniffdog-sandbox-placeholder"
CONTROL_PLANE_LABEL = ("app", "vcluster")  # the vCluster control plane's pods (they must reach the host API)
MIN_SECONDS, MAX_SECONDS, DEFAULT_SECONDS = 600, 24 * 3600, 2 * 3600

# where the probe knocks: each must FAIL for the walls to count, except the sandbox's own DNS, which must work
PROBE_IMAGE = os.getenv("SNIFFDOG_PROBE_IMAGE", "registry.k8s.io/e2e-test-images/agnhost:2.53")


def new_id() -> str:
    return "sbx-" + "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(4))


def names(sid: str) -> dict:
    return {"id": sid, "vcluster": sid, "namespace": f"sniffdog-{sid}", "context": f"sniffdog-sandbox-{sid.removeprefix('sbx-')}"}


# ── the host namespace and its walls ─────────────────────────────────────────

def namespace_body(sid: str, source: str, expires: float) -> dict:
    return {"apiVersion": "v1", "kind": "Namespace",
            "metadata": {"name": names(sid)["namespace"], "labels": {SANDBOX_LABEL: sid, **MANAGED},
                         "annotations": {EXPIRES: _iso(expires), "sniffdog.io/source": source,
                                         "sniffdog.io/purpose": "agent sandbox (virtual cluster); safe to delete"}}}


def walls_body(sid: str, allow: list[tuple[str, int | None]] | None = None) -> dict:
    """Every pod but the vCluster control plane may talk only to pods in this namespace, plus what a person
    allowed. Applied before the virtual cluster exists, so nothing ever runs without walls."""
    egress: list[dict] = [{"to": [{"podSelector": {}}]}]
    for cidr, port in allow or []:
        rule: dict = {"to": [{"ipBlock": {"cidr": cidr}}]}
        if port:
            rule["ports"] = [{"protocol": "TCP", "port": int(port)}]
        egress.append(rule)
    key, value = CONTROL_PLANE_LABEL
    return {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": "sniffdog-walls", "namespace": names(sid)["namespace"],
                         "labels": {SANDBOX_LABEL: sid, **MANAGED}},
            "spec": {"podSelector": {"matchExpressions": [{"key": key, "operator": "NotIn", "values": [value]}]},
                     "policyTypes": ["Ingress", "Egress"],
                     "ingress": [{"from": [{"podSelector": {}}]}],
                     "egress": egress}}


def parse_allow(items: list[str]) -> list[tuple[str, int | None]]:
    """`10.0.3.4/32:5432`, `10.0.0.0/16` → [(cidr, port)]. Raises ValueError with a sentence."""
    out = []
    for item in items or []:
        m = re.fullmatch(r"(\d{1,3}(?:\.\d{1,3}){3})(/\d{1,2})?(?::(\d{1,5}))?", item.strip())
        if not m:
            raise ValueError(f"'{item}' is not CIDR[:PORT], e.g. 10.0.3.4/32:5432")
        cidr = m.group(1) + (m.group(2) or "/32")
        out.append((cidr, int(m.group(3)) if m.group(3) else None))
    return out


def probe_pod(targets: list[tuple[str, str]], dns: str) -> dict:
    """A pod that knocks on each (label, host:port) and reports which answered, as one JSON line in its log.
    Positive control: the sandbox's own DNS must answer, or the probe itself is broken."""
    checks = [("dns", dns, True)] + [(label, addr, False) for label, addr in targets]
    script = " ; ".join(
        f"if /agnhost connect {addr} --timeout=4s >/dev/null 2>&1; then echo '{label}=open'; else echo '{label}=closed'; fi"
        for label, addr, _ in checks)
    return {"apiVersion": "v1", "kind": "Pod",
            "metadata": {"name": "sniffdog-walls-probe", "namespace": "default", "labels": {"sniffdog.io/probe": "walls"}},
            "spec": {"restartPolicy": "Never", "containers": [{
                "name": "probe", "image": PROBE_IMAGE, "command": ["/bin/sh", "-c", script],
                "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}}}]}}


def read_probe(log: str, targets: list[tuple[str, str]]) -> tuple[bool | None, list[str]]:
    """(walls hold? None when the probe could not tell, what got through or why it could not tell)."""
    seen = dict(line.split("=", 1) for line in (log or "").split() if "=" in line)
    if seen.get("dns") != "open":
        return None, ["the probe could not reach the sandbox's own DNS, so its other results mean nothing"]
    leaks = [label for label, _ in targets if seen.get(label) != "closed"]
    return (not leaks), leaks


# ── the copy ─────────────────────────────────────────────────────────────────

def _clean_meta(meta: dict, keep_labels: bool = True) -> dict:
    out = {"name": meta.get("name"), "namespace": meta.get("namespace")}
    if keep_labels and meta.get("labels"):
        out["labels"] = dict(meta["labels"])
    ann = {k: v for k, v in (meta.get("annotations") or {}).items()
           if not k.startswith(("kubectl.kubernetes.io/", "deployment.kubernetes.io/", "argocd.argoproj.io/",
                                "meta.helm.sh/"))}
    if ann:
        out["annotations"] = ann
    return out


def referenced(dep: dict) -> tuple[set[str], set[str]]:
    """(ConfigMap names, Secret names) the pod template refers to: volumes, envFrom, env valueFrom, pull secrets."""
    pod = ((dep.get("spec") or {}).get("template") or {}).get("spec") or {}
    cms, secs = set(), set()
    for v in pod.get("volumes") or []:
        if (v.get("configMap") or {}).get("name"):
            cms.add(v["configMap"]["name"])
        if (v.get("secret") or {}).get("secretName"):
            secs.add(v["secret"]["secretName"])
        for src in (v.get("projected") or {}).get("sources") or []:
            if (src.get("configMap") or {}).get("name"):
                cms.add(src["configMap"]["name"])
            if (src.get("secret") or {}).get("name"):
                secs.add(src["secret"]["name"])
    for c in (pod.get("containers") or []) + (pod.get("initContainers") or []):
        for ef in c.get("envFrom") or []:
            if (ef.get("configMapRef") or {}).get("name"):
                cms.add(ef["configMapRef"]["name"])
            if (ef.get("secretRef") or {}).get("name"):
                secs.add(ef["secretRef"]["name"])
        for e in c.get("env") or []:
            vf = e.get("valueFrom") or {}
            if (vf.get("configMapKeyRef") or {}).get("name"):
                cms.add(vf["configMapKeyRef"]["name"])
            if (vf.get("secretKeyRef") or {}).get("name"):
                secs.add(vf["secretKeyRef"]["name"])
    for ps in pod.get("imagePullSecrets") or []:
        if ps.get("name"):
            secs.add(ps["name"])
    return cms, secs


def copy_blockers(dep: dict) -> list[str]:
    pod = ((dep.get("spec") or {}).get("template") or {}).get("spec") or {}
    problems = []
    if pod.get("hostNetwork"):
        problems.append("it uses hostNetwork: its copy would sit on the node's network, outside the walls")
    if pod.get("hostPID") or pod.get("hostIPC"):
        problems.append("it shares the node's processes or IPC, which a sandbox cannot wall off")
    for c in pod.get("containers") or []:
        if (c.get("securityContext") or {}).get("privileged"):
            problems.append(f"container {c.get('name')} is privileged: it could step over the walls")
    return problems


def deployment_copy(dep: dict) -> tuple[dict, list[str]]:
    """(the Deployment as it should be created in the sandbox, notes on what was changed to make it fit)."""
    notes = []
    meta, spec = dep.get("metadata") or {}, copy.deepcopy(dep.get("spec") or {})
    spec["replicas"] = 1
    spec.pop("paused", None)
    pod = spec.setdefault("template", {}).setdefault("spec", {})
    for v in pod.get("volumes") or []:
        if v.get("persistentVolumeClaim"):
            claim = v.pop("persistentVolumeClaim").get("claimName")
            v["emptyDir"] = {}
            notes.append(f"volume {v.get('name')} (claim {claim}) is an empty directory in the sandbox: its data "
                         "is not copied")
    for c in pod.get("containers") or []:
        for p in c.get("ports") or []:
            if p.pop("hostPort", None):
                notes.append(f"container {c.get('name')}: hostPort removed")
    pod.pop("nodeName", None)
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": _clean_meta(meta), "spec": spec}, notes


def service_copy(svc: dict) -> dict:
    spec = copy.deepcopy(svc.get("spec") or {})
    for k in ("clusterIP", "clusterIPs", "healthCheckNodePort", "loadBalancerIP", "externalIPs", "ipFamilies",
              "ipFamilyPolicy", "loadBalancerSourceRanges", "externalTrafficPolicy", "internalTrafficPolicy"):
        spec.pop(k, None)
    if spec.get("type") in ("LoadBalancer", "NodePort"):
        spec["type"] = "ClusterIP"  # nothing outside the sandbox should be able to reach it
    for p in spec.get("ports") or []:
        p.pop("nodePort", None)
    return {"apiVersion": "v1", "kind": "Service", "metadata": _clean_meta(svc.get("metadata") or {}), "spec": spec}


def configmap_copy(cm: dict) -> dict:
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": _clean_meta(cm.get("metadata") or {}),
            "data": dict(cm.get("data") or {}), **({"binaryData": dict(cm["binaryData"])} if cm.get("binaryData")
                                                   else {})}


def secret_copy(sec: dict, with_values: bool) -> dict:
    """The Secret with its values (a person asked), or the same keys with a placeholder (the default)."""
    data = dict(sec.get("data") or {})
    if not with_values:
        import base64

        filler = base64.b64encode(PLACEHOLDER.encode()).decode()
        data = {k: filler for k in data}
    typ = sec.get("type") or "Opaque"
    if not with_values and typ == "kubernetes.io/dockerconfigjson":
        import base64

        data = {".dockerconfigjson": base64.b64encode(b'{"auths":{}}').decode()}
    return {"apiVersion": "v1", "kind": "Secret", "metadata": _clean_meta(sec.get("metadata") or {}),
            "type": typ, "data": data}


def selecting(services: list[dict], dep: dict) -> list[dict]:
    labels = (((dep.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {}
    out = []
    for s in services:
        sel = (s.get("spec") or {}).get("selector") or {}
        if sel and all(labels.get(k) == v for k, v in sel.items()):
            out.append(s)
    return out


# ── what changed in the sandbox ──────────────────────────────────────────────

def _containers(dep: dict) -> dict[str, dict]:
    pod = ((dep.get("spec") or {}).get("template") or {}).get("spec") or {}
    return {c.get("name", ""): c for c in pod.get("containers") or []}


def _env(c: dict) -> dict[str, dict]:
    return {e.get("name", ""): e for e in c.get("env") or []}


def diff(original: dict, sandbox: dict) -> tuple[list[dict], list[str], list[str]]:
    """(referee change list, what changed in words without env values, what changed but cannot be submitted)."""
    patches, words, unsupported = [], [], []
    oc, sc = _containers(original), _containers(sandbox)
    for name in sorted(set(oc) | set(sc)):
        o, s = oc.get(name), sc.get(name)
        if o is None or s is None:
            unsupported.append(f"container {name} {'added' if o is None else 'removed'}")
            continue
        patch: dict = {"container": name}
        if o.get("image") != s.get("image"):
            patch["image"] = s.get("image")
            words.append(f"{name}: image {o.get('image')} → {s.get('image')}")
        oe, se = _env(o), _env(s)
        env: dict = {}
        for k in sorted(set(oe) | set(se)):
            a, b = oe.get(k), se.get(k)
            if a == b:
                continue
            if b is None:
                env[k] = None
                words.append(f"{name}: env {k} removed")
            elif "valueFrom" in b:
                unsupported.append(f"{name}: env {k} now comes from a reference (only plain values can be submitted)")
            else:
                env[k] = str(b.get("value", ""))
                words.append(f"{name}: env {k} {'added' if a is None else 'changed'}")
        if env:
            patch["env"] = env
        res: dict = {}
        for part in ("limits", "requests"):
            ol = (o.get("resources") or {}).get(part) or {}
            sl = (s.get("resources") or {}).get(part) or {}
            for r in ("cpu", "memory"):
                if sl.get(r) and ol.get(r) != sl.get(r):
                    res.setdefault(part, {})[r] = str(sl[r])
                    words.append(f"{name}: {r} {part[:-1]} {ol.get(r) or 'none'} → {sl[r]}")
                elif ol.get(r) and not sl.get(r):
                    unsupported.append(f"{name}: {r} {part[:-1]} removed (a removal cannot be submitted)")
            extra = set(sl) - {"cpu", "memory"}
            if any(ol.get(k) != sl.get(k) for k in extra):
                unsupported.append(f"{name}: {part} other than cpu/memory changed")
        if res:
            patch["resources"] = res
        for part in ("command", "args", "livenessProbe", "readinessProbe", "startupProbe", "volumeMounts", "ports",
                     "envFrom", "securityContext"):
            if o.get(part) != s.get(part):
                unsupported.append(f"{name}: {part} changed")
        if len(patch) > 1:
            patches.append(patch)
    op = ((original.get("spec") or {}).get("template") or {}).get("spec") or {}
    sp = ((sandbox.get("spec") or {}).get("template") or {}).get("spec") or {}
    for part in ("volumes", "initContainers", "serviceAccountName", "nodeSelector", "tolerations", "affinity"):
        if op.get(part) != sp.get(part):
            unsupported.append(f"pod {part} changed")
    return patches, words, unsupported


# ── records on this machine ──────────────────────────────────────────────────

def store_dir() -> Path:
    from sniffdog import backends

    return Path(backends.HOME) / "sandboxes"


def kubeconfig_path(sid: str) -> Path:
    return store_dir() / f"{sid}.kubeconfig"


def _path(sid: str) -> Path:
    if not re.fullmatch(r"sbx-[a-z0-9]{3,12}", sid or ""):
        raise ValueError(f"'{sid}' is not a sandbox id (they look like sbx-k3m9)")
    return store_dir() / f"{sid}.json"


def save(rec: dict) -> None:
    p = _path(rec["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=1, default=str), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def load(sid: str) -> dict | None:
    try:
        return json.loads(_path(sid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def all_records() -> list[dict]:
    d = store_dir()
    if not d.is_dir():
        return []
    out = []
    for p in d.glob("sbx-*.json"):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda r: r.get("created") or 0, reverse=True)


def remove_record(sid: str) -> None:
    for p in (_path(sid), kubeconfig_path(sid)):
        try:
            p.unlink()
        except OSError:
            pass


def live(rec: dict, now: float | None = None) -> bool:
    return rec.get("status") == "ready" and (now or time.time()) < (rec.get("expires") or 0)


def _iso(t: float) -> str:
    return _dt.datetime.fromtimestamp(t, _dt.timezone.utc).isoformat(timespec="seconds")


def kubeconfig(raw: dict, sid: str, port: int) -> dict:
    """The vCluster's kubeconfig, pointed at the local port-forward and renamed to the sandbox's context."""
    cfg = copy.deepcopy(raw)
    ctx = names(sid)["context"]
    for c in cfg.get("clusters") or []:
        c["name"] = ctx
        c.setdefault("cluster", {})["server"] = f"https://127.0.0.1:{port}"
    for u in cfg.get("users") or []:
        u["name"] = ctx
    cfg["contexts"] = [{"name": ctx, "context": {"cluster": ctx, "user": ctx}}]
    cfg["current-context"] = ctx
    return cfg
