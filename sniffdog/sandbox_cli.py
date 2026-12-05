"""`sniffdog sandbox`: a walled virtual cluster where an agent (or a person) may try anything.

    sniffdog sandbox shop/checkout      # a vCluster with walls, and a copy of checkout inside it
    sniffdog sandbox sbx-k3m9       # how the copy is doing, and what changed against the original
    sniffdog sandbox submit sbx-k3m9       # what changed, sent to the referee (a person approves its live test)
    sniffdog sandbox down sbx-k3m9

The walls are checked, not assumed: a probe in the sandbox must fail to reach the internet, the real cluster's API
and the original workload. If they do not hold, nothing is copied in.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from typing import Callable, Optional

import typer
from rich.markup import escape

from backend.harness import sandboxes as S

NOW: Callable[[], float] = time.time
SLEEP: Callable[[float], None] = time.sleep
VCLUSTER_INSTALL = "https://www.vcluster.com/docs/vcluster/#deploy-vcluster"


def _console():
    from . import kit

    return kit.console()


class SandboxError(RuntimeError):
    """A failure to show as one sentence (and what to do)."""

    @property
    def sentence(self) -> str:
        return str(self)


# ── clients ──────────────────────────────────────────────────────────────────

def Host():  # noqa: N802 - kept as a name: "the host cluster", as the sandbox code reads it
    """The real cluster (the shared connection): only the sandbox's own namespace is ever written to."""
    from . import kit

    return kit.kube()

def _d(obj) -> dict:
    from backend.harness.executors import _api_dict

    return _api_dict(obj)


def _inner(kubeconfig: str):
    from kubernetes import client, config

    api = config.new_client_from_config(config_file=kubeconfig)
    api.configuration.retries = 0
    return client.CoreV1Api(api), client.AppsV1Api(api)


def _tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        if name == "vcluster":
            raise SandboxError(f"the vcluster CLI is not installed. It is open source (Apache 2.0): install it from "
                               f"{VCLUSTER_INSTALL}, then run this again.")
        raise SandboxError(f"{name} is not on PATH; the sandbox needs it to reach the virtual cluster.")
    return found


# ── the port-forward to the virtual cluster ──────────────────────────────────

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    if sys.platform == "win32":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in out.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill(pid: int | None) -> None:
    if not pid or not _alive(pid):
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def _forward(rec: dict, host_context: str) -> int:
    """Start `kubectl port-forward` to the vCluster in the background; returns its pid."""
    kubectl = _tool("kubectl")
    n = S.names(rec["id"])
    log = open(S.store_dir() / f"{rec['id']}.forward.log", "a", encoding="utf-8")  # noqa: SIM115 - the child owns it
    args = [kubectl, "port-forward", "-n", n["namespace"], f"svc/{n['vcluster']}", f"{rec['port']}:443"]
    if host_context:
        args[1:1] = ["--context", host_context]
    kw: dict = {"stdout": log, "stderr": log, "stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(args, **kw).pid


def _wait_port(port: int, seconds: float = 20) -> bool:
    until = NOW() + seconds
    while NOW() < until:
        with socket.socket() as s:
            s.settimeout(1)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        SLEEP(0.5)
    return False


def connect(rec: dict) -> None:
    """Make sure the sandbox can be reached (restart the port-forward if it stopped)."""
    if _alive(rec.get("pid")) and _wait_port(rec["port"], 2):
        return
    rec["pid"] = _forward(rec, rec.get("host_context") or "")
    S.save(rec)
    if not _wait_port(rec["port"]):
        raise SandboxError(f"could not reach the sandbox's virtual cluster (see {S.store_dir() / (rec['id'] + '.forward.log')})")


# ── up ───────────────────────────────────────────────────────────────────────

def _say(msg: str) -> None:
    _console().print(f"  {msg}")


def _create(fn, body) -> None:
    try:
        fn(body)
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) != 409:  # already there (a re-run): fine
            raise


def _wait(pred: Callable[[], object], seconds: float, every: float = 2.0):
    until = NOW() + seconds
    while True:
        try:
            got = pred()
        except Exception:  # noqa: BLE001 - not there yet
            got = None
        if got:
            return got
        if NOW() >= until:
            return None
        SLEEP(every)


def up(ns: str, name: str, seconds: int, allow: list[tuple[str, int | None]], with_secrets: bool, no_walls: bool,
       progress: Callable[[str], None] = _say) -> dict:
    """Create a sandbox with a copy of ns/name. Returns its record. Raises SandboxError with a sentence."""
    vcluster = _tool("vcluster")
    _tool("kubectl")
    host = Host()
    try:
        dep = _d(host.apps.read_namespaced_deployment(name, ns))
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            raise SandboxError(f"there is no Deployment {name} in {ns}") from None
        raise
    blockers = S.copy_blockers(dep)
    if blockers:
        raise SandboxError("this workload cannot be walled in: " + "; ".join(blockers))
    services = S.selecting(_d(host.core.list_namespaced_service(ns)).get("items") or [], dep)
    cm_names, secret_names = S.referenced(dep)

    sid = S.new_id()
    n = S.names(sid)
    now = NOW()
    rec = {"id": sid, "source": {"namespace": ns, "deployment": name}, "created": now, "expires": now + seconds,
           "status": "creating", "host_context": host.context, "namespace": n["namespace"], "port": _free_port(),
           "pid": None, "kubeconfig": str(S.kubeconfig_path(sid)), "context": n["context"],
           "walls": {"applied": not no_walls, "checked": None, "leaks": []}, "secrets": "values" if with_secrets
           else "placeholders", "allow": [f"{c}:{p}" if p else c for c, p in allow], "notes": [],
           "original": dep}
    S.save(rec)
    try:
        _create(host.core.create_namespace, S.namespace_body(sid, f"{ns}/{name}", rec["expires"]))
        if not no_walls:
            # walls first: nothing runs in this namespace before they exist
            _create(lambda b: host.net.create_namespaced_network_policy(n["namespace"], b), S.walls_body(sid, allow))
        progress(f"[muted]creating the virtual cluster {sid} (vCluster; this takes a minute)…[/]")
        args = [vcluster, "create", n["vcluster"], "-n", n["namespace"], "--connect=false"]
        if host.context:
            args += ["--context", host.context]
        run = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
        if run.returncode != 0:
            tail = " ".join((run.stderr or run.stdout or "").strip().splitlines()[-3:])[:300]
            raise SandboxError(f"vcluster could not create the virtual cluster: {tail}")
        secret = _wait(lambda: _d(host.core.read_namespaced_secret(f"vc-{n['vcluster']}", n["namespace"])), 180)
        if not secret or not (secret.get("data") or {}).get("config"):
            raise SandboxError("the virtual cluster started, but its kubeconfig (secret vc-<name>) never appeared")
        import yaml

        raw = yaml.safe_load(base64.b64decode(secret["data"]["config"]).decode("utf-8"))
        path = S.kubeconfig_path(sid)
        path.write_text(yaml.safe_dump(S.kubeconfig(raw, sid, rec["port"])), encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        rec["pid"] = _forward(rec, host.context)
        S.save(rec)
        if not _wait_port(rec["port"], 30):
            raise SandboxError("the port-forward to the virtual cluster did not open")
        icore, iapps = _inner(str(path))
        if not _wait(lambda: icore.list_namespace(), 120):
            raise SandboxError("the virtual cluster's API did not answer")
        progress("[ok]✓[/] virtual cluster " + f"[bold]{sid}[/] in namespace {escape(n['namespace'])}")

        if no_walls:
            rec["notes"].append("no walls: a person chose --no-walls, so the copy can reach whatever the cluster can")
        else:
            holds, leaks = check_walls(host, icore, dep, services)
            rec["walls"].update(checked=holds, leaks=leaks)
            S.save(rec)
            if holds is not True:
                why = (f"these were reachable from inside: {', '.join(leaks)}" if holds is False
                       else leaks[0] if leaks else "the probe did not finish")
                raise SandboxError(
                    f"the walls do not hold ({why}). Nothing was copied in. The cluster's network plugin must enforce "
                    "NetworkPolicy (Cilium and Calico do; some defaults do not).")
            progress("[ok]✓[/] walls: the internet, the real cluster's API and the original workload are out of "
                     "reach [muted](checked by a probe)[/]")

        copied = copy_in(icore, iapps, host, dep, services, cm_names, secret_names, with_secrets, rec["notes"])
        rec["copied"] = copied
        secrets_word = ("with their values" if with_secrets else "as placeholders (values not copied)")
        progress(f"[ok]✓[/] copied deployment/{escape(name)}, {len(copied['services'])} services, "
                 f"{len(copied['configmaps'])} configmaps"
                 + (f"; {len(copied['secrets'])} secrets {secrets_word}" if copied["secrets"] else ""))
        state = _wait(lambda: _ready(iapps, ns, name), 180, 3)
        rec["status"] = "ready"
        rec["ready_at"] = NOW() if state else None
        S.save(rec)
        _journal(rec, "sandbox.up", f"opened sandbox {sid} with a copy of {ns}/{name}"
                 + (" (walls checked)" if rec["walls"].get("checked") else " (no walls)"), secrets=rec["secrets"])
        if state:
            progress(f"[ok]✓[/] {escape(name)} is running in the sandbox (1 replica)")
        else:
            why = _waiting(icore, ns, dep)
            progress(f"[change]![/] {escape(name)} is not ready yet" + (f": {escape(why)}" if why else "")
                     + " [muted](the sandbox is yours to fix that in)[/]")
        return rec
    except BaseException:
        if rec.get("status") != "ready":
            teardown(rec, host)
        raise


def check_walls(host: Host, icore, dep: dict, services: list[dict]) -> tuple[bool | None, list[str]]:
    targets = [("internet", "1.1.1.1:443")]
    try:
        k = _d(host.core.read_namespaced_service("kubernetes", "default"))
        targets.append(("the real cluster's API", f"{k['spec']['clusterIP']}:{k['spec']['ports'][0]['port']}"))
    except Exception:  # noqa: BLE001
        pass
    for svc in services[:2]:
        spec = svc.get("spec") or {}
        ip, ports = spec.get("clusterIP"), spec.get("ports") or []
        if ip and ip != "None" and ports:
            targets.append((f"the original {svc['metadata']['name']} Service", f"{ip}:{ports[0].get('port')}"))
    body = S.probe_pod(targets, "kube-dns.kube-system.svc.cluster.local:53")
    try:
        icore.delete_namespaced_pod(body["metadata"]["name"], "default")
    except Exception:  # noqa: BLE001
        pass
    _wait(lambda: _gone(icore, body["metadata"]["name"]), 30)
    icore.create_namespaced_pod("default", body)
    done = _wait(lambda: (_d(icore.read_namespaced_pod(body["metadata"]["name"], "default")).get("status") or {})
                 .get("phase") in ("Succeeded", "Failed"), 150, 3)
    if not done:
        return None, ["the probe pod did not finish (it may not have been able to pull "
                      f"{S.PROBE_IMAGE}; set SNIFFDOG_PROBE_IMAGE to a mirror)"]
    log = icore.read_namespaced_pod_log(body["metadata"]["name"], "default")
    try:
        icore.delete_namespaced_pod(body["metadata"]["name"], "default")
    except Exception:  # noqa: BLE001
        pass
    return S.read_probe(log, targets)


def _gone(icore, pod: str) -> bool:
    try:
        icore.read_namespaced_pod(pod, "default")
        return False
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "status", None) == 404


def copy_in(icore, iapps, host: Host, dep: dict, services: list[dict], cm_names: set[str], secret_names: set[str],
            with_secrets: bool, notes: list[str]) -> dict:
    ns = dep["metadata"]["namespace"]
    _create(icore.create_namespace, {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}})
    copied = {"configmaps": [], "secrets": [], "services": []}
    for cm in sorted(cm_names):
        try:
            body = S.configmap_copy(_d(host.core.read_namespaced_config_map(cm, ns)))
        except Exception:  # noqa: BLE001
            notes.append(f"configmap {cm} could not be read, so it is missing in the sandbox")
            continue
        _create(lambda b: icore.create_namespaced_config_map(ns, b), body)
        copied["configmaps"].append(cm)
    for sec in sorted(secret_names):
        try:
            body = S.secret_copy(_d(host.core.read_namespaced_secret(sec, ns)), with_secrets)
        except Exception:  # noqa: BLE001
            notes.append(f"secret {sec} could not be read, so it is missing in the sandbox")
            continue
        _create(lambda b: icore.create_namespaced_secret(ns, b), body)
        copied["secrets"].append(sec)
    for svc in services:
        _create(lambda b: icore.create_namespaced_service(ns, b), S.service_copy(svc))
        copied["services"].append(svc["metadata"]["name"])
    body, more = S.deployment_copy(dep)
    notes.extend(more)
    _create(lambda b: iapps.create_namespaced_deployment(ns, b), body)
    return copied


def _ready(iapps, ns: str, name: str) -> bool:
    st = _d(iapps.read_namespaced_deployment(name, ns)).get("status") or {}
    return (st.get("availableReplicas") or 0) >= 1


def _waiting(icore, ns: str, dep: dict) -> str:
    labels = ((dep.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    try:
        pods = _d(icore.list_namespaced_pod(ns, label_selector=",".join(f"{k}={v}" for k, v in labels.items())))
    except Exception:  # noqa: BLE001
        return ""
    for p in pods.get("items") or []:
        for c in (p.get("status") or {}).get("containerStatuses") or []:
            w = (c.get("state") or {}).get("waiting") or {}
            if w.get("reason"):
                return w["reason"] + (f" ({w['message'][:120]})" if w.get("message") else "")
    return ""


def _journal(rec: dict, kind: str, words: str, **detail) -> None:
    from backend.harness import journal

    src = rec.get("source") or {}
    journal.write(kind, words, ref=rec["id"], namespace=src.get("namespace", ""), workload=src.get("deployment", ""),
                  detail=detail, context=rec.get("host_context") or "")


def teardown(rec: dict, host=None) -> list[str]:
    """Remove everything a sandbox made; idempotent. Returns what happened."""
    out = []
    _kill(rec.get("pid"))
    n = S.names(rec["id"])
    vcluster = shutil.which("vcluster")
    if vcluster:
        args = [vcluster, "delete", n["vcluster"], "-n", n["namespace"]]
        if rec.get("host_context"):
            args += ["--context", rec["host_context"]]
        try:
            subprocess.run(args, capture_output=True, text=True, timeout=300)
        except Exception:  # noqa: BLE001 - deleting the namespace below removes it anyway
            pass
    try:
        host = host or Host()
        host.core.delete_namespace(n["namespace"], propagation_policy="Background")
        out.append(f"removed namespace {n['namespace']}")
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            out.append(f"namespace {n['namespace']} was already gone")
        else:
            out.append(f"could not remove namespace {n['namespace']}: {str(exc).splitlines()[0][:120]}")
            rec["status"] = "teardown_failed"
            S.save(rec)
            return out
    if rec.get("source"):
        _journal(rec, "sandbox.down", f"closed sandbox {rec['id']}")
    try:
        S.remove_record(rec["id"])
    except ValueError:  # a namespace label that is not one of our ids: nothing stored here
        pass
    return out


# ── status, diff and submit ──────────────────────────────────────────────────

def inspect(rec: dict) -> dict:
    """How the copy is doing and what changed against the original."""
    connect(rec)
    icore, iapps = _inner(rec["kubeconfig"])
    src = rec["source"]
    try:
        now_dep = _d(iapps.read_namespaced_deployment(src["deployment"], src["namespace"]))
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            return {"exists": False, "patches": [], "words": [], "unsupported": ["the copy was deleted in the sandbox"]}
        raise
    patches, words, unsupported = S.diff(rec["original"], now_dep)
    labels = ((now_dep.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    pods = _d(icore.list_namespaced_pod(src["namespace"], label_selector=",".join(
        f"{k}={v}" for k, v in labels.items()))).get("items") or []
    restarts = sum(c.get("restartCount") or 0 for p in pods for c in (p.get("status") or {}).get("containerStatuses")
                   or [])
    ready = (now_dep.get("status") or {}).get("availableReplicas") or 0
    started = [_ts((p.get("status") or {}).get("startTime")) for p in pods]
    oldest = min([t for t in started if t] or [NOW()])
    return {"exists": True, "patches": patches, "words": words, "unsupported": unsupported, "restarts": restarts,
            "ready": ready >= 1, "running_minutes": round((NOW() - oldest) / 60, 1),
            "waiting": _waiting(icore, src["namespace"], now_dep)}


def _ts(text):
    from backend.harness.casualties import ts

    return ts(text)


def submission(rec: dict, info: dict, claim: dict | None) -> dict:
    src = rec["source"]
    summary = (f"tried in sandbox {rec['id']}: the changed copy ran {info.get('running_minutes', 0):g} min, "
               f"{info.get('restarts', 0)} restarts, {'ready' if info.get('ready') else 'not ready'}"
               + (f"; not included: {'; '.join(info['unsupported'])}" if info.get("unsupported") else ""))
    payload = {"workload": dict(src), "change": info["patches"][:3], "incident": {"summary": summary[:500]}}
    if claim:
        payload["claim"] = claim
    return payload


# ── the commands ─────────────────────────────────────────────────────────────

def _pick(sid: Optional[str]) -> dict:
    con = _console()
    if sid:
        try:
            rec = S.load(sid)
        except ValueError as e:
            con.print(f"[red]error:[/] {escape(str(e))}")
            raise typer.Exit(2) from None
        if rec is None:
            con.print(f"[red]error:[/] no sandbox {escape(sid)} on this machine. [accent]sniffdog sandbox[/] "
                      "shows them.")
            raise typer.Exit(1)
        return rec
    live = [r for r in S.all_records() if S.live(r, NOW())]
    if not live:
        con.print("No sandbox is running. Start one with [accent]sniffdog sandbox <namespace>/<deployment>[/].")
        raise typer.Exit(1)
    return live[0]


def _fail(e: Exception) -> None:
    from . import kit

    kit.fail(e)


def up_cmd(target: str = typer.Argument(..., metavar="NAMESPACE/DEPLOYMENT"),
           for_: str = typer.Option("2h", "--for", help="how long it lives: 10m to 24h"),
           allow: Optional[list[str]] = typer.Option(None, "--allow", help="CIDR[:PORT] the copy may reach "
                                                                            "(repeatable; a person only)"),
           with_secrets: bool = typer.Option(False, "--with-secrets", help="copy Secret values (a person only)"),
           no_walls: bool = typer.Option(False, "--no-walls", help="skip the walls (a person only)"),
           as_json: bool = typer.Option(False, "--json")):
    """Start a walled virtual cluster with a copy of one Deployment. Nothing in the real workload changes."""
    from backend.harness.undo import parse_duration

    con = _console()
    ns, _, name = target.rpartition("/")
    if not ns or not name:
        con.print("[red]error:[/] give it as namespace/deployment, e.g. shop/checkout")
        raise typer.Exit(2)
    if allow or with_secrets or no_walls:
        from .cli import _require_person

        _require_person("opening the sandbox's walls or copying secret values")
    try:
        seconds = parse_duration(for_, low=S.MIN_SECONDS, high=S.MAX_SECONDS)
        allowed = S.parse_allow(allow or [])
    except ValueError as e:
        con.print(f"[red]error:[/] {escape(str(e))}")
        raise typer.Exit(2) from None
    try:
        rec = up(ns, name, seconds, allowed, with_secrets, no_walls, progress=(lambda m: None) if as_json else _say)
    except typer.Exit:
        raise
    except Exception as e:  # noqa: BLE001
        _fail(e)
        return
    from . import telemetry

    telemetry.event("sandbox", outcome="up", walls=bool(rec["walls"].get("checked")), secrets=with_secrets)
    if as_json:
        typer.echo(json.dumps({k: v for k, v in rec.items() if k != "original"}, indent=2, default=str))
        return
    for note in rec.get("notes") or []:
        con.print(f"  [muted]note: {escape(note)}[/]")
    kc = rec["kubeconfig"]
    when = time.strftime("%H:%M", time.localtime(rec["expires"]))
    con.print(f"\n  [muted]use it:[/]   kubectl --kubeconfig {escape(kc)} get pods -n {escape(ns)}")
    con.print(f"  [muted]done:[/]     [accent]sniffdog sandbox submit {rec['id']}[/]  [muted]sends what changed to the "
              "referee[/]")
    con.print(f"  [muted]expires:[/]  {when}. [accent]sniffdog sandbox down {rec['id']}[/] removes it now "
              "[muted](it goes by itself the next time you run sniffdog sandbox)[/]")


def status_cmd(sandbox_id: Optional[str] = typer.Argument(None), as_json: bool = typer.Option(False, "--json")):
    """How the copy is doing in the sandbox, and what changed against the original."""
    con = _console()
    rec = _pick(sandbox_id)
    try:
        info = inspect(rec)
    except Exception as e:  # noqa: BLE001
        _fail(e)
        return
    if as_json:
        out = {**info, "id": rec["id"], "source": rec["source"], "expires": rec["expires"]}
        out["patches"] = [{**p, "env": {k: None if v is None else "…" for k, v in (p.get("env") or {}).items()}}
                          if p.get("env") else p for p in info["patches"]]  # env values are never shown
        typer.echo(json.dumps(out, indent=2, default=str))
        return
    src = f"{rec['source']['namespace']}/{rec['source']['deployment']}"
    health = ("[ok]running[/]" if info.get("ready") else "[change]not ready[/]") + (
        f", {info['restarts']} restarts" if info.get("restarts") else "") + (
        f" [muted]({escape(info['waiting'])})[/]" if info.get("waiting") else "")
    con.print(f"  [bold]{rec['id']}[/]  copy of {escape(src)}: {health}, up {info.get('running_minutes', 0):g} min")
    if info["words"]:
        con.print("  changed against the original:")
        for w in info["words"]:
            con.print(f"    [change]·[/] {escape(w)}")
    else:
        con.print("  [muted]nothing submittable has changed yet[/]")
    for u in info["unsupported"]:
        con.print(f"    [muted]· not submittable: {escape(u)}[/]")
    if info["patches"]:
        con.print(f"  next: [accent]sniffdog sandbox submit {rec['id']}[/]")


def submit_cmd(sandbox_id: Optional[str] = typer.Argument(None),
               metric: Optional[str] = typer.Option(None, "--metric", help="what the fix should move, e.g. error_rate"),
               direction: str = typer.Option("down", "--direction", help="down or up"),
               min_effect: float = typer.Option(15.0, "--min-effect", help="percent"),
               agent: str = typer.Option(os.getenv("SNIFFDOG_AGENT", "claude"), "--agent",
                                         help="the agent the fix is recorded under")):
    """Send what changed in the sandbox to the referee. A person approves its test on live traffic."""
    con = _console()
    rec = _pick(sandbox_id)
    try:
        info = inspect(rec)
    except Exception as e:  # noqa: BLE001
        _fail(e)
        return
    if not info["patches"]:
        con.print("Nothing to submit: no image, env or resources change in the sandbox."
                  + (" Also changed, but not submittable: " + "; ".join(info["unsupported"]) if info["unsupported"]
                     else ""))
        raise typer.Exit(1)
    claim = {"metric": metric, "direction": direction, "min_effect_pct": min_effect} if metric else None
    payload = submission(rec, info, claim)
    from .backends import get_backend
    from .cli import _run
    from .referee_cli import _card

    b = _run(get_backend)
    if getattr(b, "mode", "") == "local":
        _run(lambda: b.ensure_agent(agent))
    result = _run(lambda: b.referee_submit(payload, agent))
    rec.setdefault("submissions", []).append(result["submission_id"])
    S.save(rec)
    _journal(rec, "sandbox.submit", f"sent to the referee as {result['submission_id']}: " + "; ".join(info["words"]),
             submission=result["submission_id"])
    _card(b, con, _run, result["submission_id"])
    if len(info["patches"]) > 3:
        con.print("  [muted]only the first 3 containers' changes were submitted (the referee's limit)[/]")


def down_cmd(sandbox_id: Optional[str] = typer.Argument(None)):
    """Remove a sandbox now: the virtual cluster, its namespace and the copy."""
    con = _console()
    rec = _pick(sandbox_id)
    for line in teardown(rec):
        con.print(f"  [ok]✓[/] {escape(line)}" if not line.startswith("could not") else f"  [bad]✗[/] {escape(line)}")


def list_cmd(as_json: bool = typer.Option(False, "--json")):
    """Sandboxes on this machine."""
    con = _console()
    recs = S.all_records()
    if as_json:
        typer.echo(json.dumps([{k: v for k, v in r.items() if k != "original"} for r in recs], indent=2, default=str))
        return
    if not recs:
        con.print("No sandboxes. Start one with [accent]sniffdog sandbox <namespace>/<deployment>[/].")
        return
    from rich.table import Table

    t = Table(box=None, header_style="muted", pad_edge=False, padding=(0, 2))
    for col in ("id", "copy of", "status", "walls", "expires"):
        t.add_column(col, no_wrap=True)
    for r in recs:
        expired = NOW() >= (r.get("expires") or 0)
        walls = {True: "[ok]checked[/]", False: "[bad]leaked[/]", None: "[muted]-[/]"}[r.get("walls", {}).get("checked")]
        if not r.get("walls", {}).get("applied", True):
            walls = "[bad]none[/]"
        t.add_row(r["id"], f"{r['source']['namespace']}/{r['source']['deployment']}",
                  "[change]expired[/]" if expired else escape(r.get("status", "?")), walls,
                  time.strftime("%b %d %H:%M", time.localtime(r.get("expires") or 0)))
    con.print(t)
    live = [r for r in recs if S.live(r, NOW())]
    if live:
        con.print()
        status_cmd(live[0]["id"], as_json=False)


def _expire_quietly() -> None:
    """Expired sandboxes go away the next time any sandbox command runs: nobody has to remember a cleanup."""
    expired = [r for r in S.all_records() if NOW() >= (r.get("expires") or 0) or r.get("status") in
               ("creating", "teardown_failed") and NOW() - (r.get("created") or 0) > 1800]
    if not expired:
        return
    con = _console()
    for r in expired:
        lines = teardown(r)
        ok = not any(x.startswith("could not") for x in lines)
        con.print(f"  [muted]{'removed' if ok else 'could not remove'} expired sandbox {escape(r['id'])}[/]")


def sandbox_cmd(
    what: Optional[str] = typer.Argument(None, metavar="[NAMESPACE/DEPLOYMENT | ID | submit [ID] | down [ID]]",
                                         help="a workload opens a sandbox with a copy of it; an id shows one; "
                                              "nothing shows yours"),
    sid: Optional[str] = typer.Argument(None, hidden=True),
    for_: str = typer.Option("2h", "--for", help="how long a new sandbox lives: 10m to 24h"),
    allow: Optional[list[str]] = typer.Option(None, "--allow", help="CIDR[:PORT] the copy may reach (repeatable; "
                                                                     "a person only)"),
    with_secrets: bool = typer.Option(False, "--with-secrets", help="copy Secret values (a person only)"),
    no_walls: bool = typer.Option(False, "--no-walls", help="skip the walls (a person only)"),
    metric: Optional[str] = typer.Option(None, "--metric", help="with submit: what the fix should move, e.g. "
                                                                 "error_rate"),
    direction: str = typer.Option("down", "--direction", help="with submit: down or up"),
    min_effect: float = typer.Option(15.0, "--min-effect", help="with submit: percent"),
    agent: str = typer.Option(os.getenv("SNIFFDOG_AGENT", "claude"), "--agent",
                              help="with submit: the agent the fix is recorded under"),
    as_json: bool = typer.Option(False, "--json"),
):
    """A walled copy of a workload to experiment on, where nothing can reach production.

    sniffdog sandbox shop/checkout     (open one: a virtual cluster with walls and a copy of checkout)
    sniffdog sandbox                   (yours, and how the newest is doing)
    sniffdog sandbox submit [ID]       (send what changed to the referee; a person approves its live test)
    sniffdog sandbox down [ID]         (remove it now; expired ones go by themselves)
    """
    _expire_quietly()
    if what == "submit":
        return submit_cmd(sid, metric=metric, direction=direction, min_effect=min_effect, agent=agent)
    if what == "down":
        return down_cmd(sid)
    if what is None:
        return list_cmd(as_json=as_json)
    if what.startswith("sbx-"):
        return status_cmd(what, as_json=as_json)
    return up_cmd(what, for_=for_, allow=allow, with_secrets=with_secrets, no_walls=no_walls, as_json=as_json)


def register(app: typer.Typer) -> None:
    app.command("sandbox", rich_help_panel="Changes")(sandbox_cmd)