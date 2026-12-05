"""`sniffdog doctor`: what this machine is connected to, what is missing, and the one thing to do about it.

The same checks brief the chat: its banner shows the cluster and the metrics source, and the agent is
told up front when one is missing, so it explains that instead of failing three tool calls first.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass

import typer
from rich.markup import escape

from . import llm


@dataclass
class Check:
    name: str
    ok: bool | None  # None: optional, or nothing to say yet
    detail: str
    fix: str = ""


# ── the checks ───────────────────────────────────────────────────────────────

def check_model(deep: bool = True) -> Check:
    cfg, store = llm.LLMConfig.load(), llm.KeyStore()
    chain = llm.effective_chain(os.environ, cfg)
    if not chain:
        return Check("model", False, "No model provider is connected.",
                     "Run `sniffdog setup` and paste an API key (Anthropic, OpenAI, Groq, Google or OpenRouter).")
    spec = chain[0]
    provider, _, model = spec.partition(":")
    extra = f" (+{len(chain) - 1} fallback)" if len(chain) > 1 else ""
    if provider == "local":
        found = llm.find_local()
        where = f"{found[2]} at {found[0]}" if found else "a local server"
        backup = f" · {len(chain) - 1} API model{'s' if len(chain) > 2 else ''} as fallback" if len(chain) > 1 else ""
        return Check("model", True, f"{model} on this machine ({where}); nothing leaves it{backup}")
    if provider not in llm.PROVIDERS:
        return Check("model", True, f"{spec}{extra} · not checked (no key needed)")
    key = store.get(provider)
    if not key:
        return Check("model", False, f"{spec} has no API key.",
                     f"Run `sniffdog setup --provider {provider}` (or set {llm.PROVIDERS[provider].env}).")
    where = store.where(provider) or "key found"
    if not deep:
        return Check("model", True, f"{spec}{extra} · key in {where}")
    result = llm.check_key(provider, key, model=model)
    if result.ok:
        return Check("model", True, f"{spec}{extra} · key in {where} · answered")
    return Check("model", False, f"{spec}: {result.status.replace('_', ' ')} ({result.detail})", result.advice)


def check_tool_calls(deep: bool = True) -> Check:
    """How well the model in use calls Sniffdog's tools (toolcheck.py): its live record, else a short probe."""
    from . import toolcheck

    chain = llm.effective_chain(os.environ, llm.LLMConfig.load())
    if not chain:
        return Check("tool calls", None, "no model to check yet")
    spec = chain[0]
    report = toolcheck.last_probe(spec)
    if report is None and deep:
        try:
            from .agent import make_model

            report = toolcheck.probe(make_model(spec), spec)
        except Exception as exc:  # noqa: BLE001 - doctor reports, it does not crash
            return Check("tool calls", None, f"could not check {spec}: {type(exc).__name__}: {str(exc)[:120]}")
    live = toolcheck.reliability(spec, spec.partition(":")[2])
    data = toolcheck._load()
    row = data.get(spec) if int((data.get(spec) or {}).get("calls", 0)) else (data.get(spec.partition(":")[2]) or {})
    row = row or {}
    record = (f" · {round(live * 100)}% of {row['calls']} real calls clean"
              if live is not None and int(row.get("calls", 0)) >= toolcheck.MIN_CALLS else "")
    if report is None:
        return Check("tool calls", None, f"{spec}: not measured yet{record}")
    ok = report["ok"] == report["of"] and (live is None or live >= toolcheck.UNRELIABLE)
    fix = "" if ok else ("Sniffdog checks every tool call and sends broken ones back, but this model needs that "
                         "often; a stronger model first in the chain (`sniffdog setup`) will investigate faster.")
    return Check("tool calls", ok if ok else None, f"{spec}: {toolcheck.summary(report)}{record}", fix)


def check_cluster():
    """(the check, the cluster status, an API client or None)."""
    from backend.harness import kube

    status = kube.cluster_status()
    if not status.ok:
        return Check("cluster", False, status.problem, status.fix), status, None
    api = kube.api_client()
    version = f" · Kubernetes {status.version}" if status.version else ""
    return Check("cluster", True, f"{status.context}{version}"), status, api


def check_access(api) -> Check:
    """Can this identity do what Sniffdog needs: read to investigate, create deployments to test on a copy."""
    from backend.harness import kube

    read = kube.can_i(api, "list", "pods")
    create = kube.can_i(api, "create", "deployments", group="apps")
    if read is None and create is None:
        return Check("access", None, "could not ask the cluster what this account may do")
    if read is False:
        return Check("access", False, "This account can't read pods.",
                     "Ask for read access to pods, deployments and events (`kubectl auth can-i list pods`).")
    if create is False:
        return Check("access", None, "can investigate (read-only) · can't create the copies a fix is tested on",
                     "To prove fixes, this account needs to create and delete deployments in the workload's "
                     "namespace.")
    return Check("access", True, "can read pods and events · can create the copies a fix is tested on")


def check_metrics(api) -> Check:
    from backend.harness.prometheus import find_prometheus

    found = find_prometheus(api)
    if found is None:
        return Check("metrics", False, "No Prometheus found in the cluster, so a fix can't be measured yet.",
                     "Install one (for example the kube-prometheus-stack Helm chart), or set "
                     "SNIFFDOG_PROMETHEUS_URL to yours.")
    have = {}
    try:
        with found.client(timeout=8) as http:
            for name, query in (("container", "count(container_memory_working_set_bytes)"),
                                ("kube-state", "count(kube_pod_container_resource_limits)"),
                                ("http", "count(http_requests_total)")):
                body = http.get("/api/v1/query", params={"query": query}).json()
                have[name] = bool((body.get("data") or {}).get("result"))
    except Exception as exc:  # noqa: BLE001
        return Check("metrics", False, f"Prometheus at {found.label} did not answer ({type(exc).__name__}).",
                     "Check the URL (SNIFFDOG_PROMETHEUS_URL) or that the service is running.")
    missing = [what for key, what in (("container", "container metrics (cAdvisor)"),
                                      ("kube-state", "kube-state-metrics")) if not have.get(key)]
    if missing:
        return Check("metrics", None, f"Prometheus at {found.label}, but it has no {' or '.join(missing)}",
                     "Memory, CPU and restart claims need those; the kube-prometheus-stack chart ships both.")
    http_note = "" if have.get("http") else " · no http_requests_total (error-rate claims need your own queries)"
    return Check("metrics", True, f"Prometheus at {found.label}{http_note}")


def _beside_sniffdog(name: str) -> bool:
    """Is a program installed next to `sniffdog` itself (the folder may not be on PATH in a virtualenv)?"""
    import sys
    from pathlib import Path

    return any(Path(sys.argv[0]).resolve().parent.glob(f"{name}*"))


def check_guard() -> Check:
    """The program the Claude Code plugin's hook runs before a shell command."""
    if shutil.which("sniffdog-guard") or _beside_sniffdog("sniffdog-guard"):
        return Check("guard", True, "sniffdog-guard is installed (it stops untested changes to a live cluster)")
    return Check("guard", False, "sniffdog-guard is not on PATH, so the plugin's cluster guard can't run.",
                 "Reinstall Sniffdog with the installer from sniffdog.dev, then restart Claude Code.")


def check_claude_code() -> Check:
    if not shutil.which("claude"):
        return Check("claude code", None, "not installed here (optional)")
    return Check("claude code", None, "plugin: /plugin marketplace add sniffdog-dev/sniffdog_plugin, then "
                                      "/plugin install sniffdog@sniffdog")


def check_team() -> Check:
    from .backends import load_credentials

    creds = load_credentials()
    if not creds:
        return Check("team", None, "solo (teams: Sniffdog Team, https://sniffdog.dev/pricing)")
    from . import addons

    t = addons.team()
    if t is None:
        return Check("team", False, f"logged in to {creds['server']}, but Sniffdog Team is not installed: working solo",
                     "`sniffdog team install`")
    ok, detail, fix = t.doctor_check(creds)
    return Check("team", ok, detail, fix)


def check_gitops() -> Check:
    from pathlib import Path

    if os.getenv("SNIFFDOG_GITOPS_CONFIG") or Path(".sniffdog/gitops.yaml").exists():
        return Check("gitops", True, "proven fixes open pull requests")
    return Check("gitops", None, "not set up (optional): proven fixes are applied to the cluster directly")


def check_local_model() -> Check:
    """Is a model served on this machine that the agent uses first (private, no API key)?"""
    found = llm.find_local()
    if found:
        return Check("local model", True, f"{found[1]} served by {found[2]}: used first, API models only as fallback")
    return Check("local model", None, "none in use (optional): the agent uses your API model",
                 "To keep investigations on this machine, serve a model with mistral.rs or Ollama, then run "
                 "`sniffdog connect`")


def check_forecaster() -> Check:
    """The bundled forecaster loads and answers (it is what `sniffdog brief` warns from)."""
    try:
        import time

        import numpy as np

        from backend.harness import forecast as F

        t0 = time.perf_counter()
        F.Toto.predict(np.linspace(100, 200, F.CONTEXT, dtype=np.float32)[None, :])
        ms = (time.perf_counter() - t0) * 1000
    except Exception as exc:  # noqa: BLE001
        return Check("forecaster", False, f"the forecaster could not run: {str(exc).splitlines()[0][:160]}",
                     "Reinstall Sniffdog; the model ships with it.")
    return Check("forecaster", True, f"Toto 2.0 on this machine (first forecast in {ms:.0f} ms): memory and volumes "
                                     "heading for their limit")


def check_undo_timer(api) -> Check:
    """Can `sniffdog try` arm its undo in the cluster (so it fires even when the laptop closes)?"""
    from backend.harness import kube

    from backend.harness.undo import default_namespace

    ns = default_namespace()
    needed = [("cronjobs", "batch"), ("roles", "rbac.authorization.k8s.io"),
              ("rolebindings", "rbac.authorization.k8s.io"), ("serviceaccounts", "")]
    answers = {res: kube.can_i(api, "create", res, group, ns) for res, group in needed}
    if all(v is True for v in answers.values()):
        return Check("undo timer", True, f"armed in the cluster (checked in {ns}): it fires even if the terminal closes")
    missing = [r for r, v in answers.items() if v is False]
    if missing:
        return Check("undo timer", None, f"in the terminal only in {ns}: this account may not create "
                                         f"{', '.join(missing)}",
                     "That is enough to use `sniffdog try`; the undo then fires only while its terminal stays open.")
    return Check("undo timer", None, "could not ask the cluster whether the timer can be armed there")


def check_sandbox(api) -> Check:
    """Can `sniffdog sandbox` run here: the vcluster CLI, and a network plugin that enforces its walls?"""
    from backend.harness import kube

    if not shutil.which("vcluster"):
        return Check("sandbox", None, "not set up (optional): the vcluster CLI is not installed",
                     "Install it (open source) from https://www.vcluster.com/docs/vcluster/ to give agents a walled "
                     "copy of a workload to experiment on.")
    try:
        items = kube.get_json(api, "/apis/apps/v1/namespaces/kube-system/daemonsets", timeout=6).get("items") or []
    except Exception:  # noqa: BLE001
        items = []
    names = " ".join((d.get("metadata") or {}).get("name", "") for d in items)
    plugin = next((p for p in ("cilium", "calico", "antrea", "kube-router", "weave") if p in names), "")
    if plugin:
        return Check("sandbox", True, f"vcluster CLI found; {plugin} enforces the walls (each sandbox still checks "
                                      "them with a probe)")
    return Check("sandbox", None, "vcluster CLI found; no known NetworkPolicy plugin seen, so the walls may not hold",
                 "Each sandbox checks its walls with a probe and refuses to start when they leak.")


def check_slack() -> Check:
    from . import slack

    if not slack.configured():
        return Check("slack", None, "not connected (optional)",
                     "Run `sniffdog setup --slack` for the brief and every change in a channel, with Keep / Undo / "
                     "Approve buttons.")
    s = slack.settings()
    who = f"; Keep and Approve by {len(s['approvers'])} named people" if s.get("approvers") else ""
    return Check("slack", True, f"posting in {s.get('channel')}{who}; buttons work while `sniffdog brief --live` runs")


def check_blackbox() -> Check:
    import time

    from .blackbox import Store

    store = Store.existing()
    if store is None:
        return Check("black box", None, "not recording (optional): the brief reads only what the cluster still keeps",
                     "Run `sniffdog brief --live` to keep each death's last logs and events as it happens.")
    s = store.summary()
    beat = s.get("heartbeat")
    if beat and time.time() - beat < 120:
        return Check("black box", True, f"recording {s.get('scope') or ''}; {s['deaths']} deaths kept".strip())
    return Check("black box", None, f"not running now; {s['deaths']} deaths kept from earlier",
                 "Run `sniffdog brief --live` (in tmux, or as a service) to keep recording.")


# ── reports ──────────────────────────────────────────────────────────────────

def preflight() -> list[Check]:
    """The two things a chat depends on, quickly: the cluster and where metrics come from."""
    mode = os.getenv("SNIFFDOG_HARNESS_EXECUTOR", "auto").strip().lower()
    if mode == "simulated":
        return [Check("cluster", None, "simulated (demo mode: nothing real is changed)")]
    if mode not in ("auto", "k8s"):
        return []  # plan-only: no cluster is used
    cluster, _, api = check_cluster()
    if api is None:
        return [cluster, Check("metrics", None, "not checked: no cluster")]
    return [cluster, check_metrics(api)]


def environment_text(checks: list[Check]) -> str:
    """What the agent should know about this session before its first tool call."""
    by = {c.name: c for c in checks}
    lines = []
    cluster, metrics = by.get("cluster"), by.get("metrics")
    if cluster is not None and cluster.ok:
        lines.append(f"cluster: connected ({cluster.detail})")
    elif cluster is not None and cluster.ok is False:
        lines.append(f"cluster: NOT CONNECTED. {cluster.detail} Do not call the k8s_* tools: they will fail. Tell "
                     f"the user this and how to fix it: {cluster.fix}")
    if metrics is not None and metrics.ok:
        lines.append(f"metrics: {metrics.detail}")
    elif metrics is not None and cluster is not None and cluster.ok:
        lines.append(f"metrics: NOT AVAILABLE. {metrics.detail} promql_query will not work and a fix cannot be "
                     f"measured until this is fixed: {metrics.fix}")
    return "\n".join(lines)


def run_all(deep: bool = True, plugin: bool = False) -> list[Check]:
    """Everything the CLI needs; or, for the Claude Code plugin, the guard instead of a model key."""
    checks = [check_guard()] if plugin else [check_model(deep), check_tool_calls(deep), check_local_model()]
    cluster, _, api = check_cluster()
    checks.append(cluster)
    if api is not None:  # without a cluster there is nothing to say about access or metrics yet
        checks += [check_access(api), check_metrics(api), check_undo_timer(api), check_sandbox(api)]
    checks.append(check_forecaster())
    checks.append(check_blackbox())
    checks.append(check_slack())
    return checks + ([] if plugin else [check_claude_code()]) + [check_gitops(), check_team()]


def checks_table(checks: list[Check]):
    """The checks as rows: a mark and a name, then what was found, and under it the thing to do if any."""
    from rich.table import Table
    from rich.text import Text

    table = Table.grid(padding=(0, 2))
    table.add_column(no_wrap=True)
    table.add_column(overflow="fold")
    for c in checks:
        mark, style = {True: ("✓", "ok"), False: ("✗", "bad"), None: ("·", "muted")}[c.ok]
        found = Text(c.detail, style="" if c.ok is not None else "muted")
        if c.fix and c.ok is not True:
            found.append("\n" + c.fix, style="muted")
        table.add_row(Text(f"{mark} {c.name}", style=style), found)
    return table


def render(console, checks: list[Check]) -> None:
    from rich.padding import Padding

    console.print(Padding(checks_table(checks), (0, 0, 0, 2)))


def doctor(as_json: bool = typer.Option(False, "--json", help="machine-readable"),
           quick: bool = typer.Option(False, "--quick", help="skip the real call that tests the model key"),
           plugin: bool = typer.Option(False, "--plugin", help="check what the Claude Code plugin needs: the guard "
                                                               "instead of a model key (Claude does the thinking)")):
    """Check everything Sniffdog needs: the model, the cluster, permissions and metrics. Says what to fix."""
    from .cli import console

    checks = run_all(deep=not quick, plugin=plugin)
    broken = [c for c in checks if c.ok is False]
    from . import telemetry

    state = {c.name: c.ok for c in checks}
    telemetry.event("doctor", plugin=plugin, model_ok=state.get("model"), cluster_ok=state.get("cluster"),
                    access_ok=state.get("access"), metrics_ok=state.get("metrics"))
    if as_json:
        typer.echo(json.dumps([asdict(c) for c in checks], indent=2))
        raise typer.Exit(1 if broken else 0)
    console.print("[accent]sniffdog[/] · doctor\n")
    render(console, checks)
    console.print()
    if broken:
        n = len(broken)
        console.print(f"[bad]{n} thing{'s' if n != 1 else ''} to fix[/] [muted](the ✗ lines above), then run "
                      "`sniffdog doctor` again.[/]")
        raise typer.Exit(1)
    console.print("[ok]Ready.[/] [muted]" + ("Ask Claude to fix something in the cluster; its fixes go to the "
                                             "referee." if plugin else
                                             "Start with `sniffdog` and describe a symptom or paste an alert, or `sniffdog brief` for what "
                                             "died overnight.") + "[/]")
