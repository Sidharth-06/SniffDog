"""`sniffdog connect`: find what this machine can reach and connect it, so nothing has to be configured by hand.

    sniffdog connect           # look everywhere, show what was found, connect what you pick (arrow keys)
    sniffdog connect --yes     # connect the recommended choices without asking
    sniffdog connect --json    # what was found, as data

What it looks for, all at once and each with a short time limit:

  clusters  every context in every kubeconfig here: $KUBECONFIG, ~/.kube/config, other files in ~/.kube, k3s,
            Rancher Desktop. Each one is asked for its version, so you see which answer. Clusters in your cloud
            accounts (EKS, GKE, AKS) when that cloud's CLI is installed and logged in: connecting one runs the
            cloud's own command to add it to your kubeconfig.
  metrics   Prometheus in the cluster (found on every run anyway), or on this machine (localhost:9090).
  models    API keys in your environment and keychain; models served on this machine (Ollama, LM Studio,
            mistral.rs, llama.cpp, vLLM, Jan). A local model keeps everything on this machine.
  team      your team (Sniffdog Team); one named in this repository (.sniffdog/team.json: the address only);
            one running in the cluster.

Which cluster Sniffdog uses is kept in HOME/connect.json: your kubectl's current context is not changed. A
variable you set yourself (SNIFFDOG_KUBE_CONTEXT, KUBECONFIG, SNIFFDOG_PROMETHEUS_URL) always wins.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

LOCAL_MODEL_SERVERS = (("LM Studio / mistral.rs", "http://127.0.0.1:1234/v1"), ("Ollama", "http://127.0.0.1:11434/v1"),
                       ("llama.cpp", "http://127.0.0.1:8080/v1"), ("vLLM", "http://127.0.0.1:8000/v1"),
                       ("Jan", "http://127.0.0.1:1337/v1"))
PROBE_SECONDS = 3.0
CLOUD_SECONDS = 15.0


# ── what was chosen, and applying it to every command ───────────────────────

def _path() -> Path:
    from .backends import HOME

    return Path(HOME) / "connect.json"


def saved() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(**fields) -> None:
    data = {**saved(), **{k: v for k, v in fields.items()}, "updated_at": time.time()}
    data = {k: v for k, v in data.items() if v not in (None, "")}
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1), encoding="utf-8")


def ran_before() -> bool:
    return _path().is_file()


def apply_saved() -> None:
    """Called before every command: what `connect` chose, unless the person set the variable themselves."""
    s = saved()
    if s.get("kubeconfig") and Path(s["kubeconfig"]).is_file() and not os.getenv("KUBECONFIG"):
        os.environ["KUBECONFIG"] = s["kubeconfig"]
    if s.get("kube_context") and not os.getenv("SNIFFDOG_KUBE_CONTEXT"):
        os.environ["SNIFFDOG_KUBE_CONTEXT"] = s["kube_context"]
    if s.get("prometheus_url") and not os.getenv("SNIFFDOG_PROMETHEUS_URL"):
        os.environ["SNIFFDOG_PROMETHEUS_URL"] = s["prometheus_url"]


# ── what was found ───────────────────────────────────────────────────────────

@dataclass
class Cluster:
    context: str
    file: str
    server: str = ""
    ok: bool | None = None  # answered / did not / not asked
    version: str = ""
    problem: str = ""
    current: bool = False  # the one Sniffdog uses now


@dataclass
class CloudCluster:
    cloud: str  # eks | gke | aks
    name: str
    where: str  # region, zone or resource group
    command: list[str] = field(default_factory=list)  # what adds it to the kubeconfig


@dataclass
class LocalModel:
    server: str
    url: str
    models: list[str]


@dataclass
class Found:
    clusters: list[Cluster] = field(default_factory=list)
    cloud: list[CloudCluster] = field(default_factory=list)
    cloud_notes: list[str] = field(default_factory=list)
    metrics: str = ""
    metrics_local: str = ""
    keys: list[str] = field(default_factory=list)  # providers with a key
    chain: list[str] = field(default_factory=list)  # what the agent would use now
    local: list[LocalModel] = field(default_factory=list)
    team: dict = field(default_factory=dict)  # {"server", "handle", "ok", "problem"} when logged in
    team_hints: list[dict] = field(default_factory=list)  # servers found but not joined
    alertmanager: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def kubeconfig_files() -> list[str]:
    """Every kubeconfig on this machine, most likely first."""
    home = Path.home()
    out: list[str] = []
    for part in (os.getenv("KUBECONFIG") or "").split(os.pathsep):
        if part:
            out.append(part)
    out.append(str(home / ".kube" / "config"))
    kube_dir = home / ".kube"
    if kube_dir.is_dir():
        for p in sorted(kube_dir.iterdir()):
            if p.is_file() and p.name != "config" and (p.suffix in (".yaml", ".yml", ".conf", ".config", "")
                                                       or "config" in p.name) and p.stat().st_size < 2_000_000:
                out.append(str(p))
    for extra in ("/etc/rancher/k3s/k3s.yaml", str(home / ".rd" / "kube" / "config")):
        out.append(extra)
    seen, result = set(), []
    for f in out:
        key = os.path.normcase(os.path.abspath(f))
        if key not in seen and os.path.isfile(f) and os.access(f, os.R_OK):
            seen.add(key)
            result.append(f)
    return result


def _contexts(file: str) -> tuple[list[dict], str]:
    from kubernetes import config

    try:
        contexts, active = config.list_kube_config_contexts(config_file=file)
    except Exception:  # noqa: BLE001 - not a kubeconfig after all
        return [], ""
    return contexts or [], (active or {}).get("name", "")


def _probe(c: Cluster) -> Cluster:
    from backend.harness import kube

    try:
        api = kube.api_client(c.context, timeout=PROBE_SECONDS, config_file=c.file)
        c.server = api.configuration.host
        data = kube.get_json(api, "/version", timeout=PROBE_SECONDS)
        c.ok, c.version = True, str(data.get("gitVersion") or "")
    except Exception as exc:  # noqa: BLE001
        problem, _ = kube.explain(exc, context=c.context)
        c.ok, c.problem = False, problem
    return c


def find_clusters() -> list[Cluster]:
    from backend.harness import kube

    in_use = kube.current_context()
    default_file = (os.getenv("KUBECONFIG") or "").split(os.pathsep)[0] or str(Path.home() / ".kube" / "config")
    clusters: list[Cluster] = []
    seen: set[str] = set()
    for f in kubeconfig_files():
        contexts, _ = _contexts(f)
        for ctx in contexts:
            name = ctx.get("name", "")
            if not name or name in seen:
                continue  # the first file that has a context name wins, as kubectl merges them
            seen.add(name)
            clusters.append(Cluster(context=name, file=f, current=name == in_use and (
                os.path.normcase(os.path.abspath(f)) == os.path.normcase(os.path.abspath(default_file))
                or f == os.getenv("KUBECONFIG"))))
    if not clusters:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(clusters))) as pool:
        futures = [pool.submit(_probe, c) for c in clusters]
        wait(futures, timeout=PROBE_SECONDS * 2 + 2)
    for c, fut in zip(clusters, futures):
        if not fut.done():
            c.ok, c.problem = False, "no answer in time (a login helper may be waiting, or the network is down)"
    return clusters


def _run_json(cmd: list[str]) -> Any:
    exe = shutil.which(cmd[0])
    if not exe:
        return None
    r = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, timeout=CLOUD_SECONDS)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1][:160] if (r.stderr or r.stdout).strip()
                           else f"{cmd[0]} failed")
    return json.loads(r.stdout or "null")


def find_cloud(known: set[str]) -> tuple[list[CloudCluster], list[str]]:
    """Clusters in the cloud accounts this machine is logged in to that are not in any kubeconfig yet."""
    out: list[CloudCluster] = []
    notes: list[str] = []

    def eks():
        data = _run_json(["aws", "eks", "list-clusters", "--output", "json"])
        if data is None:
            return
        region = subprocess.run([shutil.which("aws") or "aws", "configure", "get", "region"], capture_output=True,
                                text=True, timeout=CLOUD_SECONDS).stdout.strip()
        for name in data.get("clusters") or []:
            out.append(CloudCluster("eks", name, region or "default region",
                                    ["aws", "eks", "update-kubeconfig", "--name", name]
                                    + (["--region", region] if region else [])))

    def gke():
        data = _run_json(["gcloud", "container", "clusters", "list", "--format=json"])
        for c in data or []:
            out.append(CloudCluster("gke", c.get("name", ""), c.get("location", ""),
                                    ["gcloud", "container", "clusters", "get-credentials", c.get("name", ""),
                                     "--location", c.get("location", "")]))

    def aks():
        data = _run_json(["az", "aks", "list", "-o", "json"])
        for c in data or []:
            out.append(CloudCluster("aks", c.get("name", ""), c.get("resourceGroup", ""),
                                    ["az", "aks", "get-credentials", "-g", c.get("resourceGroup", ""), "-n",
                                     c.get("name", "")]))

    tasks = {"AWS": eks, "Google Cloud": gke, "Azure": aks}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {name: pool.submit(fn) for name, fn in tasks.items()}
        wait(list(futures.values()), timeout=CLOUD_SECONDS + 2)
    login = {"AWS": "`aws sso login` (or `aws login`)", "Google Cloud": "`gcloud auth login`", "Azure": "`az login`"}
    for name, fut in futures.items():
        if not fut.done():
            notes.append(f"{name}: its CLI did not answer in time")
        elif fut.exception() is not None:
            text = str(fut.exception()).lower()
            if any(w in text for w in ("expired", "login", "credentials", "authenticat", "token", "not logged")):
                notes.append(f"{name}: the CLI is installed but not logged in. Run {login[name]}, then "
                             "`sniffdog connect` again, to list its clusters")
            else:
                notes.append(f"{name}: could not list clusters ({str(fut.exception())[:120]})")
    fresh = [c for c in out if c.name and not any(c.name in k for k in known)]
    return fresh, notes


def find_local_models() -> list[LocalModel]:
    import httpx

    def one(server: str, url: str) -> LocalModel | None:
        try:
            data = httpx.get(url + "/models", timeout=0.6).json()
            ids = [m.get("id", "") for m in data.get("data") or [] if m.get("id")]
        except Exception:  # noqa: BLE001 - nothing there
            return None
        return LocalModel(server, url, ids) if ids else None

    with ThreadPoolExecutor(max_workers=len(LOCAL_MODEL_SERVERS)) as pool:
        found = list(pool.map(lambda s: one(*s), LOCAL_MODEL_SERVERS))
    return [f for f in found if f]


def find_team(api=None) -> tuple[dict, list[dict], str]:
    """(the team this CLI is on, servers found but not joined, an Alertmanager in the cluster)."""
    from . import addons
    from .backends import load_credentials

    team: dict = {}
    hints: list[dict] = []
    creds = load_credentials()
    if creds:
        t = addons.team()
        team = (t.team_status(creds) if t is not None
                else {"server": creds["server"], "ok": False, "problem": addons.NO_TEAM})
    else:
        for path in [Path.cwd(), *Path.cwd().parents]:
            f = path / ".sniffdog" / "team.json"
            if f.is_file():
                try:
                    server = json.loads(f.read_text(encoding="utf-8")).get("server", "")
                except (OSError, ValueError):
                    server = ""
                if server:
                    hints.append({"server": server, "source": f"this repository ({f})", "ok": _healthy(server)})
                break
        if os.getenv("SNIFFDOG_SERVER_URL") and not os.getenv("SNIFFDOG_TOKEN"):
            hints.append({"server": os.environ["SNIFFDOG_SERVER_URL"], "source": "SNIFFDOG_SERVER_URL",
                          "ok": _healthy(os.environ["SNIFFDOG_SERVER_URL"])})
    alertmanager = ""
    if api is not None:
        from backend.harness import kube

        try:
            svcs = kube.get_json(api, "/api/v1/services", timeout=PROBE_SECONDS).get("items") or []
        except Exception:  # noqa: BLE001
            svcs = []
        for s in svcs:
            meta = s.get("metadata") or {}
            labels, name, ns = meta.get("labels") or {}, meta.get("name", ""), meta.get("namespace", "")
            if not team and (labels.get("app.kubernetes.io/name") == "sniffdog" or name in ("sniffdog",
                                                                                            "sniffdog-server")):
                hints.append({"server": f"service {ns}/{name} in the cluster", "source": "the cluster", "ok": None})
            if not alertmanager and "alertmanager" in name and "operated" not in name:
                alertmanager = f"{ns}/{name}"
    return team, hints, alertmanager


def _healthy(server: str) -> bool:
    import httpx

    try:
        return httpx.get(server.rstrip("/") + "/api/health", timeout=2).status_code < 500
    except Exception:  # noqa: BLE001
        return False


def discover(cloud: bool = True) -> Found:
    """Everything at once; each source has its own time limit, so a slow one never holds up the rest."""
    from . import llm

    f = Found()
    with ThreadPoolExecutor(max_workers=4) as pool:
        clusters = pool.submit(find_clusters)
        local = pool.submit(find_local_models)
        prom_local = pool.submit(_local_prometheus)
        keys = pool.submit(_keys)
        f.clusters = clusters.result()
        f.local = local.result()
        f.metrics_local = prom_local.result()
        f.keys = keys.result()
    f.chain = llm.effective_chain(os.environ, llm.LLMConfig.load())
    known = {c.context for c in f.clusters} | {c.server for c in f.clusters}
    api = None
    using = next((c for c in f.clusters if c.current and c.ok), None) or next((c for c in f.clusters if c.ok), None)
    with ThreadPoolExecutor(max_workers=3) as pool:
        cloud_f = pool.submit(find_cloud, known) if cloud else None
        if using is not None:
            from backend.harness import kube

            try:
                api = kube.api_client(using.context, timeout=PROBE_SECONDS, config_file=using.file)
            except Exception:  # noqa: BLE001
                api = None
        team_f = pool.submit(find_team, api)
        metrics_f = pool.submit(_cluster_prometheus, api) if api is not None else None
        if cloud_f is not None:
            f.cloud, f.cloud_notes = cloud_f.result()
        f.team, f.team_hints, f.alertmanager = team_f.result()
        f.metrics = metrics_f.result() if metrics_f is not None else ""
    return f


def _keys() -> list[str]:
    from . import llm

    store = llm.KeyStore()
    out = []
    for pid, p in llm.PROVIDERS.items():
        try:
            if os.getenv(p.env) or store.get(pid):
                out.append(pid)
        except Exception:  # noqa: BLE001 - a locked keychain
            continue
    return out


def _local_prometheus() -> str:
    import httpx

    url = "http://127.0.0.1:9090"
    try:
        return url if httpx.get(url + "/api/v1/status/buildinfo", timeout=0.6).status_code == 200 else ""
    except Exception:  # noqa: BLE001
        return ""


def _cluster_prometheus(api) -> str:
    from backend.harness import prometheus

    try:
        found = prometheus.find_prometheus(api)
    except Exception:  # noqa: BLE001
        return ""
    return found.label if found else ""
