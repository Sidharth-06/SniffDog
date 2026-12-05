"""The undo timer: any change to a Deployment reverts by itself unless a person keeps it.

Network engineers have ``commit confirmed``; Kubernetes has nothing like it. ``sniffdog try -- <command>``
runs any command, compares the namespace's Deployments before and after, and arms an undo for what changed.

Two timers guard every change, so the undo still happens when the laptop closes:

* in the terminal, which watches the rollout and the metrics and undoes at once when the change is unhealthy;
* in the cluster (a dead man's switch): a CronJob per changed Deployment, scheduled for the minute after the
  deadline, running the official kubectl image under a ServiceAccount that can touch only those Deployments.
  Its last step deletes its own CronJob, so it can never fire again. ``keep`` and ``undo`` delete it sooner.

Everything here works on API-shaped dicts (camelCase) and takes its clients as arguments, so it is testable
without a cluster. Nothing here prints; the CLI decides what a person sees.
"""

from __future__ import annotations

import copy
import datetime as _dt
import hashlib
import json
import os
import re
import secrets
import shlex
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

UNDO_LABEL = "sniffdog.io/undo"
REVISION = "deployment.kubernetes.io/revision"
MANAGED = {"app.kubernetes.io/managed-by": "sniffdog"}

# status of a change, as stored and shown
ARMED, KEPT, UNDONE, AUTO_UNDONE, EXPIRED, FAILED, NO_CHANGE = (
    "armed", "kept", "undone", "auto_undone", "expired", "failed", "no_change")
FINISHED = {KEPT, UNDONE, AUTO_UNDONE, EXPIRED, FAILED, NO_CHANGE}

MIN_SECONDS, MAX_SECONDS, DEFAULT_SECONDS = 60, 24 * 3600, 600
EXTEND_SECONDS = 300

# a new pod stuck in one of these for this long is a broken change, not a slow start
STUCK = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError", "RunContainerError",
         "CreateContainerError", "InvalidImageName"}
STUCK_SECONDS = 45.0

# a metric is "clearly worse" when it is this much worse than before, by at least the floor, this many times running
WORSE_RATIO = 0.20
WORSE_FLOOR = {"error_rate": 1.0, "p99_latency": 50.0}  # percentage points; milliseconds
WORSE_READINGS = 3
WATCHED_METRICS = ("error_rate", "p99_latency")


# ── durations, ids, commands ──────────────────────────────────────────────────

def parse_duration(text: str, *, low: int = MIN_SECONDS, high: int = MAX_SECONDS) -> int:
    """`90s`, `10m`, `2h`, `1h30m`, `7d` → seconds, within [low, high]. Raises ValueError with a sentence."""
    t = (text or "").strip().lower().replace(" ", "")
    parts = re.findall(r"(\d+(?:\.\d+)?)([smhd])", t)
    if not t or not parts or "".join(n + u for n, u in parts) != t:
        raise ValueError(f"'{text}' is not a duration: use something like 90s, 10m, 2h or 7d")
    total = int(sum(float(n) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[u] for n, u in parts))
    if not low <= total <= high:
        raise ValueError(f"'{text}' is out of range: use {human_duration(low)} to {human_duration(high)}")
    return total


def human_duration(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    if s >= 3600:
        h, m = divmod(s // 60, 60)
        return f"{h}h" + (f"{m}m" if m else "")
    if s >= 60:
        m, r = divmod(s, 60)
        return f"{m}m" + (f"{r}s" if r else "")
    return f"{s}s"


def clock_left(seconds: float) -> str:
    """`6:12`, or `1:02:03` past an hour: how a countdown reads."""
    s = max(0, int(seconds))
    h, rest = divmod(s, 3600)
    m, r = divmod(rest, 60)
    return f"{h}:{m:02d}:{r:02d}" if h else f"{m}:{r:02d}"


def new_id() -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i: ids are read aloud and typed at 3am
    return "ch_" + "".join(secrets.choice(alphabet) for _ in range(6))


_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)=(.*)$", re.S)


def mask_command(argv: list[str]) -> str:
    """The command as a person would read it, with every value of NAME=value hidden: env values are never shown."""
    out = []
    for tok in argv:
        if tok.startswith("-"):
            flag, eq, rest = tok.partition("=")
            if eq and "=" in rest:  # --from-literal=KEY=value
                key = rest.split("=", 1)[0]
                tok = f"{flag}={key}=…"
        else:
            m = _ASSIGN.match(tok)
            if m and not tok.startswith(("deploy/", "deployment/")):
                tok = f"{m.group(1)}=…"
        out.append(tok if re.fullmatch(r"[\w@%+=:,./…-]+", tok) else shlex.quote(tok))
    return " ".join(out)


def command_target(argv: list[str]) -> dict:
    """What a wrapped command says about where it runs: namespace, context, and whether it is Helm."""
    ns = ctx = None
    for i, tok in enumerate(argv):
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if tok in ("-n", "--namespace"):
            ns = nxt
        elif tok.startswith("--namespace="):
            ns = tok.split("=", 1)[1]
        elif tok.startswith("-n") and len(tok) > 2 and not tok.startswith("--"):
            ns = tok[2:]
        elif tok == "--context":
            ctx = nxt
        elif tok.startswith("--context="):
            ctx = tok.split("=", 1)[1]
        elif tok == "--kube-context":  # helm's spelling
            ctx = nxt
    prog = re.split(r"[\\/]", argv[0])[-1].lower().removesuffix(".exe") if argv else ""
    return {"namespace": ns, "context": ctx, "helm": prog == "helm" or "helm" in [a.lower() for a in argv[:3]],
            "all_namespaces": any(a in ("-A", "--all-namespaces") for a in argv)}


# ── what changed ──────────────────────────────────────────────────────────────

def _strip_template(template: dict) -> dict:
    """A pod template as it should compare: without the hash label a ReplicaSet adds."""
    t = copy.deepcopy(template or {})
    labels = (t.get("metadata") or {}).get("labels") or {}
    labels.pop("pod-template-hash", None)
    return t


def snapshot_entry(dep: dict) -> dict:
    meta, spec = dep.get("metadata") or {}, dep.get("spec") or {}
    return {
        "name": meta.get("name", ""),
        "uid": meta.get("uid", ""),
        "generation": meta.get("generation"),
        "revision": str((meta.get("annotations") or {}).get(REVISION) or ""),
        "replicas": spec.get("replicas"),
        "template": _strip_template(spec.get("template") or {}),
        # what it takes to recreate it if the command deletes it
        "labels": dict(meta.get("labels") or {}),
        "annotations": {k: v for k, v in (meta.get("annotations") or {}).items()
                        if k != REVISION and not k.startswith("kubectl.kubernetes.io/last-applied")},
        "spec": {k: copy.deepcopy(v) for k, v in spec.items() if k != "template"},
    }


def snapshot(deployments: list[dict]) -> dict[str, dict]:
    return {e["name"]: e for e in (snapshot_entry(d) for d in deployments) if e["name"]}


@dataclass
class Change:
    name: str
    kind: str  # deployments: template | replicas | both | created | deleted; other kinds: changed | created | deleted
    words: list[str]  # what changed, for a person, with no env values
    before: dict | None = None  # the snapshot entry before the command (None when it was created)
    after_revision: str = ""
    resource: str = "deployment"  # deployment | statefulset | daemonset | configmap | service | hpa
    after_print: str = ""  # fingerprint right after the command (other kinds): "changed again since?"

    @property
    def template_changed(self) -> bool:
        return self.kind in ("template", "both")

    @property
    def replicas_changed(self) -> bool:
        return self.kind in ("replicas", "both")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Change":
        return cls(**{k: d.get(k) for k in ("name", "kind", "words", "before", "after_revision")},
                   resource=d.get("resource") or "deployment", after_print=d.get("after_print") or "")

    @property
    def ref(self) -> str:
        return f"{self.resource}/{self.name}"


# ── every other kind `try` covers ─────────────────────────────────────────────
# Deployments keep their own path above (`rollout undo` keeps their history). These are restored from the exact
# object as it was before the command, kept here and, for the cluster timer, in a ConfigMap the undo Job mounts.
# Secrets are never covered: undoing them would mean storing their values.

OTHER_KINDS = {  # resource -> (api group, version, plural, Kind)
    "statefulset": ("apps", "v1", "statefulsets", "StatefulSet"),
    "daemonset": ("apps", "v1", "daemonsets", "DaemonSet"),
    "configmap": ("", "v1", "configmaps", "ConfigMap"),
    "service": ("", "v1", "services", "Service"),
    "hpa": ("autoscaling", "v2", "horizontalpodautoscalers", "HorizontalPodAutoscaler"),
}
WORKLOAD_KINDS = ("deployment", "statefulset", "daemonset")
COVERAGE = ("The undo timer covers Deployments, StatefulSets, DaemonSets, ConfigMaps, Services and autoscalers (HPA). "
            "Secrets are not undone: that would mean storing their values.")
SKIP_CONFIGMAPS = {"kube-root-ca.crt"}
_VOLATILE_META = ("resourceVersion", "uid", "creationTimestamp", "managedFields", "generation", "selfLink",
                  "deletionTimestamp", "deletionGracePeriodSeconds")


def api_path(resource: str, namespace: str, name: str | None = None) -> str:
    group, version, plural, _ = OTHER_KINDS[resource]
    base = f"/api/{version}" if not group else f"/apis/{group}/{version}"
    return f"{base}/namespaces/{namespace}/{plural}" + (f"/{name}" if name else "")


def clean_object(resource: str, obj: dict) -> dict:
    """The object as it can be sent back: no status, no server-managed metadata."""
    group, version, _, kind = OTHER_KINDS[resource]
    o = copy.deepcopy(obj)
    o.pop("status", None)
    o["apiVersion"], o["kind"] = (f"{group}/{version}" if group else version), kind
    meta = o.setdefault("metadata", {})
    for k in _VOLATILE_META:
        meta.pop(k, None)
    return o


def fingerprint(resource: str, obj: dict) -> str:
    """What `try` compares, per kind: what a person changes, not what the server keeps updating."""
    if resource == "configmap":
        part = {"data": obj.get("data") or {}, "binaryData": obj.get("binaryData") or {}}
    else:
        part = copy.deepcopy(obj.get("spec") or {})
        if resource == "service":
            for k in ("clusterIP", "clusterIPs", "ipFamilies", "ipFamilyPolicy", "healthCheckNodePort"):
                part.pop(k, None)
    part["labels"] = (obj.get("metadata") or {}).get("labels") or {}
    return hashlib.sha256(json.dumps(part, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _managed_by_us(obj: dict) -> bool:
    labels = (obj.get("metadata") or {}).get("labels") or {}
    return labels.get("app.kubernetes.io/managed-by") == "sniffdog" or UNDO_LABEL in labels


def snapshot_others(clients: "Clients", namespace: str) -> dict[tuple[str, str], dict]:
    """Every covered object of the namespace except Deployments: (resource, name) -> entry. A kind the account may
    not list is left out (and the change list says what was watched)."""
    from . import kube

    out: dict[tuple[str, str], dict] = {}
    if clients.api is None:
        return out
    for resource in OTHER_KINDS:
        try:
            items = kube.get_json(clients.api, api_path(resource, namespace)).get("items") or []
        except Exception:  # noqa: BLE001 - not allowed, or an API the cluster lacks
            continue
        for obj in items:
            name = (obj.get("metadata") or {}).get("name", "")
            if not name or _managed_by_us(obj) or (resource == "configmap" and name in SKIP_CONFIGMAPS):
                continue
            out[(resource, name)] = {"resource": resource, "name": name,
                                     "uid": (obj.get("metadata") or {}).get("uid", ""),
                                     "print": fingerprint(resource, obj), "object": clean_object(resource, obj)}
    return out


def describe_other(resource: str, old: dict, new: dict) -> list[str]:
    """What changed, in a few words; ConfigMaps by key name, never by value."""
    if resource == "configmap":
        od = {**(old.get("data") or {}), **(old.get("binaryData") or {})}
        nd = {**(new.get("data") or {}), **(new.get("binaryData") or {})}
        words = [f"key {k} added" for k in sorted(set(nd) - set(od))]
        words += [f"key {k} removed" for k in sorted(set(od) - set(nd))]
        words += [f"key {k} changed" for k in sorted(set(od) & set(nd)) if od[k] != nd[k]]
        return words or ["labels changed"]
    os_, ns_ = old.get("spec") or {}, new.get("spec") or {}
    if resource in ("statefulset", "daemonset"):
        words = describe_template(os_.get("template") or {}, ns_.get("template") or {}) \
            if os_.get("template") != ns_.get("template") else []
        if os_.get("replicas") != ns_.get("replicas"):
            words.append(f"replicas {os_.get('replicas')} → {ns_.get('replicas')}")
        if os_.get("updateStrategy") != ns_.get("updateStrategy"):
            words.append("update strategy changed")
        return words or ["spec changed"]
    if resource == "hpa":
        words = [f"{k} {os_.get(k)} → {ns_.get(k)}" for k in ("minReplicas", "maxReplicas") if os_.get(k) != ns_.get(k)]
        if os_.get("metrics") != ns_.get("metrics"):
            words.append("scaling targets changed")
        if os_.get("behavior") != ns_.get("behavior"):
            words.append("scaling behaviour changed")
        return words or ["spec changed"]
    words = []
    if os_.get("type") != ns_.get("type"):
        words.append(f"type {os_.get('type')} → {ns_.get('type')}")
    if os_.get("selector") != ns_.get("selector"):
        words.append("selector changed")
    if os_.get("ports") != ns_.get("ports"):
        words.append("ports changed")
    return words or ["spec changed"]


def diff_others(before: dict, after: dict) -> list[Change]:
    out: list[Change] = []
    for key in sorted(set(before) | set(after)):
        resource, name = key
        b, a = before.get(key), after.get(key)
        if b and not a:
            out.append(Change(name, "deleted", ["deleted"], before=b, resource=resource))
        elif a and not b:
            out.append(Change(name, "created", ["created"], resource=resource, after_print=a["print"]))
        elif b and a and (b["uid"] != a["uid"] or b["print"] != a["print"]):
            words = describe_other(resource, b["object"], a["object"]) if b["uid"] == a["uid"] else \
                ["deleted and created again"]
            out.append(Change(name, "changed", words, before=b, resource=resource, after_print=a["print"]))
    return out


def read_other(clients: "Clients", namespace: str, resource: str, name: str) -> dict | None:
    from . import kube

    try:
        return kube.get_json(clients.api, api_path(resource, namespace, name))
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            return None
        raise


def _send(clients: "Clients", method: str, path: str, body: dict | None = None) -> None:
    from . import kube

    status, data = kube.request(clients.api, method, path, body=body)
    if not 200 <= status <= 299 and not (method == "DELETE" and status == 404):
        raise kube.ApiError(status, kube._reason(data), data)


def undo_other(clients: "Clients", namespace: str, change: Change, attempts: int = 3) -> tuple[bool, str]:
    """Put one non-Deployment object back exactly as it was; safe after the cluster timer already did."""
    ref = change.ref
    for _ in range(attempts):
        try:
            current = read_other(clients, namespace, change.resource, change.name)
            if is_reverted(current, change):
                return True, f"{ref} is already back as it was"
            if change.kind == "created":
                _send(clients, "DELETE", api_path(change.resource, namespace, change.name))
                return True, f"{ref} removed (the command created it)"
            body = copy.deepcopy((change.before or {})["object"])
            body.setdefault("metadata", {})["namespace"] = namespace
            if current is None:  # deleted: create it again, letting the cluster pick a new address
                if change.resource == "service":
                    for k in ("clusterIP", "clusterIPs"):
                        body.get("spec", {}).pop(k, None)
                _send(clients, "POST", api_path(change.resource, namespace), body)
                return True, f"{ref} recreated as it was before the command"
            body["metadata"]["resourceVersion"] = (current.get("metadata") or {}).get("resourceVersion")
            if change.resource == "service":  # immutable once set: keep what the cluster has now
                for k in ("clusterIP", "clusterIPs"):
                    if k in (current.get("spec") or {}):
                        body.setdefault("spec", {})[k] = current["spec"][k]
            _send(clients, "PUT", api_path(change.resource, namespace, change.name), body)
            return True, f"{ref} restored"
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) == 409:
                continue
            return False, f"{ref} could not be restored: {_first_line(exc)}"
    return False, f"{ref} kept changing while it was being restored; check it with kubectl"


def dependents(configmap: str, deployments: list[dict]) -> list[str]:
    """Deployments that read a ConfigMap (env, envFrom, volumes): whose health to watch when it changes."""
    from .sandboxes import referenced

    return sorted(d["metadata"]["name"] for d in deployments if configmap in referenced(d)[0])


def diff(before: dict[str, dict], after: dict[str, dict]) -> list[Change]:
    out: list[Change] = []
    for name in sorted(set(before) | set(after)):
        b, a = before.get(name), after.get(name)
        if b and not a:
            out.append(Change(name, "deleted", ["deleted"], before=b))
        elif a and not b:
            out.append(Change(name, "created", ["created"], after_revision=a["revision"]))
        elif b and a and (b["uid"] != a["uid"]):
            out.append(Change(name, "deleted", ["deleted and created again"], before=b, after_revision=a["revision"]))
        elif b and a and b["generation"] != a["generation"]:
            tpl = b["template"] != a["template"]
            rep = b["replicas"] != a["replicas"]
            if not (tpl or rep):
                continue  # e.g. paused/strategy edits: nothing a rollback would restore
            words = describe_template(b["template"], a["template"]) if tpl else []
            if rep:
                words.append(f"replicas {b['replicas']} → {a['replicas']}")
            out.append(Change(name, "both" if tpl and rep else ("template" if tpl else "replicas"), words,
                              before=b, after_revision=a["revision"]))
    return out


def _containers(template: dict) -> dict[str, dict]:
    return {c.get("name", ""): c for c in ((template.get("spec") or {}).get("containers") or [])}


def _env_names(c: dict) -> dict[str, str]:
    """env NAME → a fingerprint of its value (never shown; only used to see that it changed)."""
    out = {}
    for e in c.get("env") or []:
        out[e.get("name", "")] = json.dumps({k: v for k, v in e.items() if k != "name"}, sort_keys=True)
    return out


def describe_template(old: dict, new: dict) -> list[str]:
    """What changed between two pod templates, in a few words each, naming env variables but never their values."""
    words: list[str] = []
    oc, nc = _containers(old), _containers(new)
    many = len(set(oc) | set(nc)) > 1
    for name in sorted(set(oc) | set(nc)):
        where = f" ({name})" if many else ""
        o, n = oc.get(name), nc.get(name)
        if o is None:
            words.append(f"container {name} added")
            continue
        if n is None:
            words.append(f"container {name} removed")
            continue
        if o.get("image") != n.get("image"):
            words.append(f"image {_short_image(o.get('image'))} → {_short_image(n.get('image'))}{where}")
        oe, ne = _env_names(o), _env_names(n)
        for k in sorted(set(ne) - set(oe)):
            words.append(f"env {k} added{where}")
        for k in sorted(set(oe) - set(ne)):
            words.append(f"env {k} removed{where}")
        for k in sorted(set(oe) & set(ne)):
            if oe[k] != ne[k]:
                words.append(f"env {k} changed{where}")
        if json.dumps(o.get("envFrom"), sort_keys=True) != json.dumps(n.get("envFrom"), sort_keys=True):
            words.append(f"envFrom changed{where}")
        for part in ("limits", "requests"):
            ol = (o.get("resources") or {}).get(part) or {}
            nl = (n.get("resources") or {}).get(part) or {}
            for res in sorted(set(ol) | set(nl)):
                if ol.get(res) != nl.get(res):
                    words.append(f"{res} {part[:-1]} {ol.get(res) or 'none'} → {nl.get(res) or 'none'}{where}")
        for part in ("command", "args"):
            if o.get(part) != n.get(part):
                words.append(f"{part} changed{where}")
        for part in ("livenessProbe", "readinessProbe", "startupProbe"):
            if o.get(part) != n.get(part):
                words.append(f"{part.replace('Probe', ' probe')} changed{where}")
    om, nm = (old.get("metadata") or {}), (new.get("metadata") or {})
    oa = {k: v for k, v in (om.get("annotations") or {}).items()}
    na = {k: v for k, v in (nm.get("annotations") or {}).items()}
    restart_keys = {"kubectl.kubernetes.io/restartedAt", "sniffdog.ai/restartedAt"}
    if any(oa.get(k) != na.get(k) for k in restart_keys):
        words.append("restarted")
    if not words:
        words.append("pod template changed")
    return words


_KINDS = {"deploy", "deployment", "deployments", "deployment.apps", "deployments.apps"}


def named_deployments(argv: list[str]) -> list[str]:
    """Deployments a command names (`deploy/x`, `deployment x`), to read their metrics before it runs."""
    out = []
    for i, tok in enumerate(argv):
        kind, slash, name = tok.partition("/")
        if slash and kind.lower() in _KINDS and name:
            out.append(name)
        elif tok.lower() in _KINDS and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
            out.append(argv[i + 1].split("/")[-1])
    return list(dict.fromkeys(out))


def _short_image(image: str | None) -> str:
    if not image:
        return "none"
    return image.rsplit("/", 1)[-1]


# ── the cluster timer ─────────────────────────────────────────────────────────

def kubectl_image(git_version: str) -> str:
    """The official kubectl image matching the cluster, e.g. registry.k8s.io/kubectl:v1.30.2."""
    if os.getenv("SNIFFDOG_KUBECTL_IMAGE"):
        return os.environ["SNIFFDOG_KUBECTL_IMAGE"]
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", git_version or "")
    tag = f"v{m.group(1)}.{m.group(2)}.{m.group(3)}" if m else "v1.31.0"
    return f"registry.k8s.io/kubectl:{tag}"


def cron_minute_after(deadline: float) -> str:
    """A cron schedule for the first whole minute strictly after the deadline (UTC)."""
    at = _dt.datetime.fromtimestamp(deadline, _dt.timezone.utc).replace(second=0, microsecond=0)
    at += _dt.timedelta(minutes=1)
    return f"{at.minute} {at.hour} {at.day} {at.month} *"


SNAP_MOUNT = "/sniffdog-snapshot"


def timer_names(change_id: str, changes: list[Change]) -> dict:
    base = f"sniffdog-undo-{change_id.removeprefix('ch_')}"
    return {"account": base, "role": base, "binding": base, "snapshot": f"{base}-snapshot",
            "cronjobs": {c.ref: f"{base}-{i}" for i, c in enumerate(changes) if timer_covers(c)},
            "files": {c.ref: f"{i}.json" for i, c in enumerate(changes) if c.resource != "deployment"}}


def timer_covers(change: Change) -> bool:
    """A deleted Deployment cannot be put back by `rollout undo` (there is nothing left to roll back to); every
    other kind is restored from its saved object, deleted ones included."""
    return change.resource != "deployment" or change.kind != "deleted"


def undo_steps(change: Change, namespace: str, snap_file: str = "") -> list[list[str]]:
    """kubectl arguments that undo one change, in order (the image's entrypoint is kubectl)."""
    if change.resource != "deployment":
        plural = OTHER_KINDS[change.resource][2]
        if change.kind == "created":
            return [["delete", plural, change.name, "-n", namespace, "--ignore-not-found"]]
        return [["create" if change.kind == "deleted" else "replace", "-f", f"{SNAP_MOUNT}/{snap_file}"]]
    if change.kind == "created":
        return [["delete", "deployment", change.name, "-n", namespace, "--ignore-not-found"]]
    steps = []
    if change.template_changed and change.before and change.before.get("revision"):
        steps.append(["rollout", "undo", f"deployment/{change.name}", "-n", namespace,
                      f"--to-revision={change.before['revision']}"])
    if change.replicas_changed and change.before and change.before.get("replicas") is not None:
        steps.append(["scale", f"deployment/{change.name}", "-n", namespace,
                      f"--replicas={change.before['replicas']}"])
    return steps


def role_rules(names: dict, changes: list[Change]) -> list[dict]:
    """Only what the undo commands need, only in this namespace, only on these objects (create cannot be limited
    by name in Kubernetes, so a deleted object's kind is the one rule without names)."""
    covered = [c for c in changes if timer_covers(c)]
    rules = []
    for resource in sorted({c.resource for c in covered if c.resource != "deployment"}):
        group, _, plural, _ = OTHER_KINDS[resource]
        mine = [c for c in covered if c.resource == resource]
        verbs = {"get", "update", "patch"} | ({"delete"} if any(c.kind == "created" for c in mine) else set())
        rules.append({"apiGroups": [group], "resources": [plural], "resourceNames": sorted({c.name for c in mine}),
                      "verbs": sorted(verbs)})
        if any(c.kind == "deleted" for c in mine):
            rules.append({"apiGroups": [group], "resources": [plural], "verbs": ["create"]})
    covered = [c for c in covered if c.resource == "deployment"]
    if not covered:
        rules.append({"apiGroups": ["batch"], "resources": ["cronjobs"],
                      "resourceNames": sorted(names["cronjobs"].values()), "verbs": ["get", "delete"]})
        return rules
    deps = sorted({c.name for c in covered})
    verbs = {"get", "patch", "update"}
    if any(c.kind == "created" for c in covered):
        verbs.add("delete")
    rules.append({"apiGroups": ["apps"], "resources": ["deployments"], "resourceNames": deps, "verbs": sorted(verbs)})
    if any(c.template_changed for c in covered):
        # `rollout undo` reads the history; list cannot be limited by name
        rules.append({"apiGroups": ["apps"], "resources": ["replicasets"], "verbs": ["get", "list"]})
    if any(c.replicas_changed for c in covered):
        rules.append({"apiGroups": ["apps"], "resources": ["deployments/scale"], "resourceNames": deps,
                      "verbs": ["get", "patch", "update"]})
    rules.append({"apiGroups": ["batch"], "resources": ["cronjobs"],
                  "resourceNames": sorted(names["cronjobs"].values()), "verbs": ["get", "delete"]})
    return rules


def timer_bodies(change_id: str, namespace: str, changes: list[Change], deadline: float, image: str,
                 command: str) -> list[tuple[str, dict]]:
    """(kind, body) for every object of the cluster timer, in the order they must be created."""
    names = timer_names(change_id, changes)
    labels = {UNDO_LABEL: change_id, **MANAGED}
    note = {"sniffdog.io/purpose": "undo timer: reverts a change unless it is kept; safe to delete",
            "sniffdog.io/command": command[:500]}

    def meta(name: str) -> dict:
        return {"name": name, "namespace": namespace, "labels": dict(labels), "annotations": dict(note)}

    out: list[tuple[str, dict]] = [
        ("ServiceAccount", {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": meta(names["account"])}),
        ("Role", {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": meta(names["role"]),
                  "rules": role_rules(names, changes)}),
        ("RoleBinding", {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
                         "metadata": meta(names["binding"]),
                         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": names["role"]},
                         "subjects": [{"kind": "ServiceAccount", "name": names["account"], "namespace": namespace}]}),
    ]
    saved = {names["files"][c.ref]: json.dumps((c.before or {})["object"], default=str)
             for c in changes if c.resource != "deployment" and c.kind != "created" and c.before}
    if saved:  # the objects as they were, for the Job to send back (`kubectl replace` / `create`)
        out.append(("ConfigMap", {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta(names["snapshot"]),
                                  "data": saved}))
    for c in changes:
        if not timer_covers(c):
            continue
        cron = names["cronjobs"][c.ref]
        out.append(("CronJob", cronjob_body(cron, namespace, c, deadline, image, names["account"], labels, note,
                                            snapshot=names["snapshot"] if saved else "",
                                            snap_file=names["files"].get(c.ref, ""))))
    return out


def _container(name: str, image: str, args: list[str]) -> dict:
    return {"name": name, "image": image, "args": args,
            "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
            "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                "runAsNonRoot": True, "runAsUser": 65532, "capabilities": {"drop": ["ALL"]}}}


def cronjob_body(name: str, namespace: str, change: Change, deadline: float, image: str, account: str,
                 labels: dict, note: dict, snapshot: str = "", snap_file: str = "") -> dict:
    steps = undo_steps(change, namespace, snap_file)
    # the undo runs as init containers, in order; the last step deletes this CronJob so it never fires again
    init = [_container(f"undo-{i}", image, args) for i, args in enumerate(steps)]
    volumes = []
    if snapshot and snap_file:
        for c in init:
            c["volumeMounts"] = [{"name": "snapshot", "mountPath": SNAP_MOUNT, "readOnly": True}]
        volumes = [{"name": "snapshot", "configMap": {"name": snapshot}}]
    finish = _container("disarm", image, ["delete", "cronjob", name, "-n", namespace, "--ignore-not-found"])
    pod_labels = {UNDO_LABEL: labels[UNDO_LABEL]}
    return {
        "apiVersion": "batch/v1", "kind": "CronJob",
        "metadata": {"name": name, "namespace": namespace, "labels": dict(labels),
                     "annotations": {**note, "sniffdog.io/target": change.ref}},
        "spec": {
            "schedule": cron_minute_after(deadline),
            "timeZone": "Etc/UTC",
            "concurrencyPolicy": "Forbid",
            "startingDeadlineSeconds": 600,
            "successfulJobsHistoryLimit": 1,
            "failedJobsHistoryLimit": 1,
            "jobTemplate": {
                "metadata": {"labels": dict(pod_labels)},
                "spec": {
                    "backoffLimit": 2,
                    "ttlSecondsAfterFinished": 3600,
                    "template": {
                        "metadata": {"labels": dict(pod_labels)},
                        "spec": {"serviceAccountName": account, "restartPolicy": "Never",
                                 "initContainers": init, "containers": [finish],
                                 **({"volumes": volumes} if volumes else {})},
                    },
                },
            },
        },
    }


# ── talking to the cluster ────────────────────────────────────────────────────

@dataclass
class Clients:
    """The Kubernetes clients the undo timer uses (duck-typed; tests pass fakes)."""

    apps: Any
    core: Any
    batch: Any = None
    rbac: Any = None
    version: Callable[[], str] = lambda: ""
    context: str = ""
    api: Any = None  # the ApiClient, for permission checks and Prometheus; None in tests


def may_arm(clients: Clients, namespace: str) -> tuple[bool | None, str]:
    """Can this account create the cluster timer here? (yes/no/unknown, what is missing)."""
    if clients.api is None:
        return None, ""
    from . import kube

    needed = [("create", "cronjobs", "batch"), ("create", "roles", "rbac.authorization.k8s.io"),
              ("create", "rolebindings", "rbac.authorization.k8s.io"), ("create", "serviceaccounts", "")]
    missing = [res for verb, res, group in needed if kube.can_i(clients.api, verb, res, group, namespace) is False]
    if missing:
        return False, f"your account may not create {', '.join(missing)} in {namespace}"
    return True, ""


def real_clients(context: str | None = None) -> Clients:
    from kubernetes import client

    from . import kube

    api = kube.api_client(context)

    def version() -> str:
        try:
            return str(kube.get_json(api, "/version").get("gitVersion") or "")
        except Exception:  # noqa: BLE001
            return ""

    return Clients(apps=client.AppsV1Api(api), core=client.CoreV1Api(api), batch=client.BatchV1Api(api),
                   rbac=client.RbacAuthorizationV1Api(api), version=version, context=kube.current_context(context),
                   api=api)


def _d(obj) -> dict:
    from .executors import _api_dict

    return _api_dict(obj)


def list_deployments(clients: Clients, namespace: str) -> list[dict]:
    return _d(clients.apps.list_namespaced_deployment(namespace)).get("items") or []


def default_namespace(context: str | None = None) -> str:
    try:
        from kubernetes import config

        from . import kube

        contexts, active = config.list_kube_config_contexts(config_file=kube._kubeconfig())
        wanted = context or os.getenv("SNIFFDOG_KUBE_CONTEXT")
        chosen = next((c for c in contexts if c.get("name") == wanted), None) if wanted else active
        return ((chosen or {}).get("context") or {}).get("namespace") or "default"
    except Exception:  # noqa: BLE001
        return "default"


def arm_cluster_timer(clients: Clients, change_id: str, namespace: str, changes: list[Change], deadline: float,
                      command: str) -> tuple[bool, str, list[str]]:
    """(armed, why not, names created). Anything half-made is removed again when a later step fails."""
    if not any(timer_covers(c) for c in changes):
        return False, "a deleted Deployment cannot be restored from inside the cluster", []
    if sum(len(json.dumps((c.before or {}).get("object") or {}, default=str)) for c in changes
           if c.resource != "deployment") > 900_000:
        return False, "the saved objects are too big for one ConfigMap (1 MiB)", []
    if clients.batch is None or clients.rbac is None:
        return False, "no access to create Jobs and Roles", []
    image = kubectl_image(clients.version())
    made: list[tuple[str, str]] = []
    try:
        for kind, body in timer_bodies(change_id, namespace, changes, deadline, image, command):
            create = {"ServiceAccount": lambda b: clients.core.create_namespaced_service_account(namespace, b),
                      "Role": lambda b: clients.rbac.create_namespaced_role(namespace, b),
                      "RoleBinding": lambda b: clients.rbac.create_namespaced_role_binding(namespace, b),
                      "CronJob": lambda b: clients.batch.create_namespaced_cron_job(namespace, b),
                      "ConfigMap": lambda b: clients.core.create_namespaced_config_map(namespace, b)}[kind]
            create(body)
            made.append((kind, body["metadata"]["name"]))
    except Exception as exc:  # noqa: BLE001 - forbidden, or an old cluster without CronJob timeZone
        disarm(clients, namespace, change_id, names=made)
        status = getattr(exc, "status", None)
        if status == 403:
            why = "your account may not create a ServiceAccount, Role and CronJob in this namespace"
        elif status == 422:
            why = "the cluster rejected the CronJob (Kubernetes 1.27 or newer is needed for its time zone)"
        else:
            why = f"creating the timer failed ({_first_line(exc)})"
        return False, why, []
    return True, "", [f"{k}/{n}" for k, n in made]


def reschedule(clients: Clients, namespace: str, cronjobs: list[str], deadline: float) -> bool:
    ok = True
    for name in cronjobs:
        try:
            clients.batch.patch_namespaced_cron_job(name, namespace, {"spec": {"schedule": cron_minute_after(deadline)}})
        except Exception:  # noqa: BLE001
            ok = False
    return ok


def disarm(clients: Clients, namespace: str, change_id: str, names: list[tuple[str, str]] | None = None) -> list[str]:
    """Delete the timer objects (all of them, by label, unless given). Idempotent; returns what was removed."""
    removed: list[str] = []
    if clients.batch is None and clients.rbac is None:
        return removed
    selector = f"{UNDO_LABEL}={change_id}"
    deleters = {
        "CronJob": (lambda: clients.batch.list_namespaced_cron_job(namespace, label_selector=selector),
                    lambda n: clients.batch.delete_namespaced_cron_job(n, namespace, propagation_policy="Background")),
        "RoleBinding": (lambda: clients.rbac.list_namespaced_role_binding(namespace, label_selector=selector),
                        lambda n: clients.rbac.delete_namespaced_role_binding(n, namespace)),
        "Role": (lambda: clients.rbac.list_namespaced_role(namespace, label_selector=selector),
                 lambda n: clients.rbac.delete_namespaced_role(n, namespace)),
        "ServiceAccount": (lambda: clients.core.list_namespaced_service_account(namespace, label_selector=selector),
                           lambda n: clients.core.delete_namespaced_service_account(n, namespace)),
        "ConfigMap": (lambda: clients.core.list_namespaced_config_map(namespace, label_selector=selector),
                      lambda n: clients.core.delete_namespaced_config_map(n, namespace)),
    }
    for kind in ("CronJob", "RoleBinding", "Role", "ServiceAccount", "ConfigMap"):
        lister, deleter = deleters[kind]
        if names is not None:
            targets = [n for k, n in names if k == kind]
        else:
            try:
                targets = [(i.get("metadata") or {}).get("name") for i in (_d(lister()).get("items") or [])]
            except Exception:  # noqa: BLE001
                continue
        for n in targets:
            try:
                deleter(n)
                removed.append(f"{kind}/{n}")
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "status", None) != 404:
                    continue
    return removed


def timer_fired(clients: Clients, namespace: str, change_id: str) -> str | None:
    """'done', 'failed' or None: what the cluster timer's Job did, as far as the cluster still knows."""
    try:
        jobs = _d(clients.batch.list_namespaced_job(namespace, label_selector=f"{UNDO_LABEL}={change_id}")).get("items")
    except Exception:  # noqa: BLE001
        return None
    states = []
    for j in jobs or []:
        st = j.get("status") or {}
        states.append("done" if st.get("succeeded") else ("failed" if st.get("failed") and not st.get("active")
                                                          else "running"))
    if not states:
        return None
    return "done" if all(s == "done" for s in states) else ("failed" if "failed" in states else "running")


def _first_line(exc: BaseException) -> str:
    text = str(getattr(exc, "reason", "") or exc).strip().splitlines()
    return (text[0] if text else type(exc).__name__)[:160]


# ── undoing from the terminal ─────────────────────────────────────────────────

def is_reverted(current: dict | None, change: Change) -> bool:
    """Is this object already back the way it was (the cluster timer or a person got there first)?"""
    if change.kind == "created":
        return current is None
    if current is None:
        return False
    if change.resource != "deployment":
        return change.kind == "deleted" or fingerprint(change.resource, current) == (change.before or {}).get("print")
    entry = snapshot_entry(current)
    before = change.before or {}
    if change.kind == "deleted":
        return True  # something by that name exists again: recreating it would fight whoever did that
    same_tpl = entry["template"] == before.get("template")
    same_rep = entry["replicas"] == before.get("replicas")
    return (same_tpl or not change.template_changed) and (same_rep or not change.replicas_changed)


def read_deployment(clients: Clients, namespace: str, name: str) -> dict | None:
    try:
        return _d(clients.apps.read_namespaced_deployment(name, namespace))
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            return None
        raise


def undo_change(clients: Clients, namespace: str, change: Change, attempts: int = 3) -> tuple[bool, str]:
    """Restore one object as it was; (ok, what happened). Safe to run after the cluster timer already did it."""
    if change.resource != "deployment":
        return undo_other(clients, namespace, change, attempts)
    for _ in range(attempts):
        try:
            current = read_deployment(clients, namespace, change.name)
            if is_reverted(current, change):
                return True, f"{change.name} is already back as it was"
            if change.kind == "created":
                clients.apps.delete_namespaced_deployment(change.name, namespace, propagation_policy="Background")
                return True, f"{change.name} removed (the command created it)"
            before = change.before or {}
            if change.kind == "deleted":
                body = {"apiVersion": "apps/v1", "kind": "Deployment",
                        "metadata": {"name": change.name, "namespace": namespace, "labels": before.get("labels") or {},
                                     "annotations": before.get("annotations") or {}},
                        "spec": {**copy.deepcopy(before.get("spec") or {}), "template": before.get("template")}}
                clients.apps.create_namespaced_deployment(namespace, body)
                return True, f"{change.name} recreated from the snapshot taken before the command"
            body = copy.deepcopy(current)
            if change.template_changed:
                body["spec"]["template"] = copy.deepcopy(before["template"])
            if change.replicas_changed:
                body["spec"]["replicas"] = before["replicas"]
            # replace with the resourceVersion just read: if anything changed it in between, read again
            clients.apps.replace_namespaced_deployment(change.name, namespace, body)
            parts = (["pod template"] if change.template_changed else []) + (
                [f"{before['replicas']} replicas"] if change.replicas_changed else [])
            return True, f"{change.name} restored ({' and '.join(parts)})"
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) == 409:
                continue
            return False, f"{change.name} could not be restored: {_first_line(exc)}"
    return False, f"{change.name} kept changing while it was being restored; check it with kubectl"


# ── health ────────────────────────────────────────────────────────────────────

@dataclass
class Health:
    """One reading of how the changed workloads are doing."""

    at: float
    rollout: dict = field(default_factory=dict)  # name -> {desired, updated, ready, available, unavailable, done}
    waiting: dict = field(default_factory=dict)  # reason -> number of new pods in it
    waiting_message: str = ""
    restarts: int = 0  # since the change
    oom_kills: int = 0  # on new pods, since the change
    metrics: dict = field(default_factory=dict)  # deployment -> metric -> value now
    progress_deadline: bool = False


def _rollout(dep: dict) -> dict:
    spec, st = dep.get("spec") or {}, dep.get("status") or {}
    desired = spec.get("replicas") if spec.get("replicas") is not None else 1
    meta = dep.get("metadata") or {}
    observed = (st.get("observedGeneration") or 0) >= (meta.get("generation") or 0)
    updated, ready = st.get("updatedReplicas") or 0, st.get("readyReplicas") or 0
    available, unavailable = st.get("availableReplicas") or 0, st.get("unavailableReplicas") or 0
    done = observed and updated >= desired and available >= desired and (st.get("replicas") or 0) <= desired
    return {"desired": desired, "updated": updated, "ready": ready, "available": available,
            "unavailable": unavailable, "done": done}


def _rollout_other(resource: str, obj: dict) -> dict:
    """The same summary as _rollout for a StatefulSet or DaemonSet."""
    st, meta = obj.get("status") or {}, obj.get("metadata") or {}
    observed = (st.get("observedGeneration") or 0) >= (meta.get("generation") or 0)
    if resource == "daemonset":
        desired = st.get("desiredNumberScheduled") or 0
        updated, ready = st.get("updatedNumberScheduled") or 0, st.get("numberReady") or 0
        available = st.get("numberAvailable") or 0
    else:
        desired = (obj.get("spec") or {}).get("replicas") or 0
        updated, ready = st.get("updatedReplicas") or 0, st.get("readyReplicas") or 0
        available = st.get("availableReplicas", ready) or 0
    done = observed and updated >= desired and available >= desired
    return {"desired": desired, "updated": updated, "ready": ready, "available": available,
            "unavailable": max(0, desired - available), "done": done}


def _pods_of(clients: Clients, namespace: str, dep: dict) -> list[dict]:
    labels = ((dep.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    if not labels:
        return []
    selector = ",".join(f"{k}={v}" for k, v in labels.items())
    return _d(clients.core.list_namespaced_pod(namespace, label_selector=selector)).get("items") or []


def _ts(text: str | None) -> float:
    if not text:
        return 0.0
    try:
        return _dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


class Watcher:
    """Reads the changed Deployments' health; restarts and OOM kills count only from the moment of the change."""

    def __init__(self, clients: Clients, namespace: str, changes: list[Change], started: float,
                 metric_read: Callable[[str, str], float | None] | None = None,
                 also: list[str] | None = None) -> None:
        """``also``: Deployments to watch although they did not change (they read a ConfigMap that did)."""
        self.clients, self.namespace, self.changes, self.started = clients, namespace, changes, started
        self.metric_read = metric_read
        self.watch = [(c.resource, c.name) for c in changes
                      if c.resource in WORKLOAD_KINDS and c.kind != "deleted"]
        self.watch += [("deployment", n) for n in also or [] if ("deployment", n) not in self.watch]
        self._base: dict[str, int] = {}  # pod/container -> restarts not caused by the change

    def baseline(self, names: list[str]) -> dict[str, dict]:
        """Metric levels of these Deployments just before the change: name -> metric -> value."""
        out: dict[str, dict] = {}
        for name in names:
            for m in WATCHED_METRICS:
                v = self._metric(name, m)
                if v is not None:
                    out.setdefault(name, {})[m] = v
        return out

    def _metric(self, name: str, metric: str) -> float | None:
        if self.metric_read is None:
            return None
        from .prometheus import k8s_entity_id

        try:
            return self.metric_read(k8s_entity_id(self.namespace, name), metric)
        except Exception:  # noqa: BLE001
            return None

    def read(self, now: float) -> Health:
        h = Health(at=now)
        counts: dict[str, int] = {}
        for resource, name in self.watch:
            dep = (read_deployment(self.clients, self.namespace, name) if resource == "deployment"
                   else read_other(self.clients, self.namespace, resource, name))
            if dep is None:
                continue
            h.rollout[name] = _rollout(dep) if resource == "deployment" else _rollout_other(resource, dep)
            for cond in (dep.get("status") or {}).get("conditions") or []:
                if cond.get("type") == "Progressing" and cond.get("reason") == "ProgressDeadlineExceeded":
                    h.progress_deadline = True
            for pod in _pods_of(self.clients, self.namespace, dep):
                pname = (pod.get("metadata") or {}).get("name", "")
                created = _ts((pod.get("metadata") or {}).get("creationTimestamp"))
                new_pod = created >= self.started - 5
                for st in (pod.get("status") or {}).get("containerStatuses") or []:
                    key = f"{pname}/{st.get('name')}"
                    counts[key] = st.get("restartCount") or 0
                    # a pod made by the change counts from zero; an older pod from when watching began
                    self._base.setdefault(key, 0 if new_pod else counts[key])
                    waiting = (st.get("state") or {}).get("waiting") or {}
                    if new_pod and waiting.get("reason") in STUCK:
                        h.waiting[waiting["reason"]] = h.waiting.get(waiting["reason"], 0) + 1
                        h.waiting_message = h.waiting_message or (waiting.get("message") or "")[:160]
                    last = (st.get("lastState") or {}).get("terminated") or {}
                    if last.get("reason") == "OOMKilled" and _ts(last.get("finishedAt")) >= self.started:
                        h.oom_kills += 1
            for m in WATCHED_METRICS if resource == "deployment" else ():  # the metric names match Deployment pods
                v = self._metric(name, m)
                if v is not None:
                    h.metrics.setdefault(name, {})[m] = v
        h.restarts = sum(max(0, v - self._base.get(k, 0)) for k, v in counts.items())
        return h


class Rules:
    """When to undo on its own. Never on one noisy reading: each rule needs evidence that persists."""

    def __init__(self, before: dict[str, dict], *, stuck_seconds: float = STUCK_SECONDS,
                 readings: int = WORSE_READINGS) -> None:
        self.before = {k: dict(v) for k, v in (before or {}).items()}  # deployment -> metric -> level before
        self.stuck_seconds, self.readings = stuck_seconds, readings
        self._stuck_since: float | None = None
        self._worse: dict[tuple[str, str], int] = {}

    def worse(self, name: str, metric: str, now_value: float | None) -> bool:
        b = (self.before.get(name) or {}).get(metric)
        if b is None or now_value is None:
            return False
        return now_value > b * (1 + WORSE_RATIO) and now_value - b >= WORSE_FLOOR.get(metric, 0.0)

    def check(self, h: Health) -> str | None:
        """A one-sentence reason to undo now, or None."""
        if h.oom_kills:
            return ("a new pod was OOMKilled after the change"
                    if h.oom_kills == 1 else f"new pods were OOMKilled {h.oom_kills} times after the change")
        if h.waiting:
            self._stuck_since = self._stuck_since if self._stuck_since is not None else h.at
            if h.at - self._stuck_since >= self.stuck_seconds:
                reason = max(h.waiting, key=h.waiting.get)
                n = h.waiting[reason]
                msg = f": {h.waiting_message}" if h.waiting_message else ""
                return (f"{'a new pod has' if n == 1 else f'{n} new pods have'} been in {reason} for "
                        f"{human_duration(h.at - self._stuck_since)}{msg}")
        else:
            self._stuck_since = None
        if h.progress_deadline:
            return "the rollout passed its progress deadline without finishing"
        for name in sorted(set(self.before) | set(h.metrics)):
            for m in WATCHED_METRICS:
                v = (h.metrics.get(name) or {}).get(m)
                if v is None:
                    continue  # a missing reading neither counts against the change nor resets the count
                if self.worse(name, m, v):
                    self._worse[(name, m)] = self._worse.get((name, m), 0) + 1
                    if self._worse[(name, m)] >= self.readings:
                        b = self.before[name][m]
                        return (f"{metric_label(m)} of {name} rose from {fmt_metric(m, b)} to {fmt_metric(m, v)} "
                                f"and stayed there for {self.readings} readings in a row")
                else:
                    self._worse[(name, m)] = 0
        return None


def metric_label(metric: str) -> str:
    return {"error_rate": "error rate", "p99_latency": "p99 latency"}.get(metric, metric.replace("_", " "))


def fmt_metric(metric: str, v: float | None) -> str:
    if v is None:
        return "-"
    if metric == "error_rate":
        return f"{v:.2g}%" if v < 10 else f"{v:.0f}%"
    if metric == "p99_latency":
        return f"{v:.0f} ms"
    return f"{v:.3g}"


# ── the record of each change: on this machine, and on the team server when logged in ──
# On a team, every save also goes to the server, so a teammate sees the change on its timer and can keep or undo
# it from their own terminal. A change made on another machine is fetched from the server when it is asked for.


REMOTE_EVERY = 10.0
_remote: dict[str, tuple[float, dict | None]] = {}


def _team():
    try:
        from sniffdog import addons

        return addons.sync()
    except Exception:  # noqa: BLE001 - used without the CLI
        return None

def store_dir() -> Path:
    from sniffdog import backends

    return Path(backends.HOME) / "changes"


def _path(change_id: str) -> Path:
    if not re.fullmatch(r"ch_[a-z0-9]{4,12}", change_id or ""):
        raise ValueError(f"'{change_id}' is not a change id (they look like ch_ab3k9z)")
    return store_dir() / f"{change_id}.json"


def _keep_local_snapshots(record: dict, path: Path) -> dict:
    """A copy from the team server can still carry sealed snapshots (no key here, or an older copy): never let it
    replace the snapshots this machine already has in the clear, or a later undo here would be impossible."""
    changes = record.get("changes") or []
    if not any(isinstance(c.get("before"), dict) and set(c["before"]) == {"sealed"} for c in changes):
        return record
    try:
        here = {c.get("name"): c.get("before") for c in json.loads(path.read_text(encoding="utf-8")).get("changes") or []}
    except (OSError, ValueError):
        return record
    kept = []
    for c in changes:
        before = c.get("before")
        if isinstance(before, dict) and set(before) == {"sealed"} and here.get(c.get("name")) is not None:
            c = {**c, "before": here[c.get("name")]}
        kept.append(c)
    return {**record, "changes": kept}


def save(record: dict, *, share: bool = True) -> None:
    record = {k: v for k, v in record.items() if k != "locked"}  # how this machine sees it, not part of the record
    if not record.get("by"):
        try:
            from sniffdog.addons import me

            record["by"] = me()
        except Exception:  # noqa: BLE001
            pass
    path = _path(record["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    record = _keep_local_snapshots(record, path)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=1, default=str), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)  # the snapshot is enough to see how the workload is configured
    except OSError:
        pass
    os.replace(tmp, path)
    team = _team() if share else None
    if team is not None and record.get("namespace"):
        team.push_change(record)  # sealed and queued; the server keeps its own author and updated_by


def load(change_id: str) -> dict | None:
    """This machine's record of a change; on a team, the server's when it is newer or only there."""
    try:
        path = _path(change_id)
    except ValueError:
        return None
    try:
        here = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        here = None
    team = _team()
    there = None
    if team is not None:  # `try` polls its own record every second: ask the server at most every few seconds
        hit = _remote.get(change_id)
        if hit and time.time() - hit[0] < REMOTE_EVERY:
            there = hit[1]
        else:
            there = team.pull_change(change_id)
            _remote[change_id] = (time.time(), there)
    return _newer(here, there)


def _newer(here: dict | None, there: dict | None) -> dict | None:
    """Two copies of one change. The server's is the team's truth (it says who kept or undid it), except when this
    machine finished the change and the server has not heard yet: a finished change never goes back to armed."""
    if here is None or there is None:
        return here or there
    if here.get("status") != ARMED and there.get("status") == ARMED:
        return here
    if here.get("status") == ARMED and there.get("status") != ARMED:
        save(dict(there), share=False)  # a teammate kept or undid it: this machine's copy catches up
    return there


def update(change_id: str, **fields) -> dict | None:
    record = load(change_id)
    if record is None:
        return None
    record.update(fields)
    save(record)
    return record


def all_records(limit: int = 50) -> list[dict]:
    """Recent changes, newest first: this machine's, and on a team everyone's (those this person may see)."""
    d = store_dir()
    mine: dict[str, dict] = {}
    if d.is_dir():
        for p in d.glob("ch_*.json"):
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
                mine[r["id"]] = r
            except (OSError, ValueError, KeyError):
                continue
    team = _team()
    for r in (team.pull_changes(max(limit, 50)) or []) if team is not None else []:
        if r.get("id"):
            mine[r["id"]] = _newer(mine.get(r["id"]), r)
    out = sorted(mine.values(), key=lambda r: r.get("created") or 0, reverse=True)
    return out[:limit]


def latest_armed(by: str | None = None) -> dict | None:
    """The newest change still on a timer; with ``by``, only one that person made (so a bare `keep` never picks a
    teammate's change)."""
    return next((r for r in all_records(500) if r.get("status") == ARMED and (by is None or r.get("by") in (by, None))),
                None)


def finish(record: dict, status: str, reason: str = "", now: float | None = None) -> dict:
    record.update(status=status, reason=reason, finished=now or time.time())
    save(record)
    return record
