"""The `sniffdog connect` command: what `connect.discover()` found, and one arrow-key choice per decision."""

from __future__ import annotations

import json
import os
import subprocess
import shutil
import time
from pathlib import Path
from typing import Any, Optional

import typer
from rich.markup import escape

from . import connect as C
from . import kit


def pick(message: str, options: list[tuple[Any, str]], default: Any = None) -> Any:
    """An arrow-key choice in the terminal (Enter picks, Ctrl+C means none). None without a terminal."""
    from .cli import _can_prompt

    if not options or not _can_prompt():
        return default
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.shortcuts import choice
    from prompt_toolkit.styles import Style

    style = Style.from_dict({"selected-option": "bold #34d399", "number": "#8b9bb4", "frame.border": "#10b981"})
    try:
        return choice(message=HTML(f"<b>{_esc(message)}</b>"), options=[(v, HTML(_esc(label))) for v, label in options],
                      default=default if any(v == default for v, _ in options) else options[0][0], style=style,
                      symbol="❯")
    except (KeyboardInterrupt, EOFError):
        return None


def short_model(model_id: str) -> str:
    """`hf.co/unsloth/Qwen3.5-4B-GGUF:Q4_K_M` reads as `Qwen3.5-4B-GGUF:Q4_K_M`."""
    return model_id.rsplit("/", 1)[-1] if "/" in model_id else model_id


def _esc(text: str) -> str:
    import html

    return html.escape(text, quote=False)


# ── showing what was found ───────────────────────────────────────────────────

def render(con, f: C.Found) -> None:
    con.print()
    con.print("  [bold]clusters[/]")
    if not f.clusters and not f.cloud:
        con.print("    [bad]✗[/] none found: no kubeconfig on this machine and no cloud CLI logged in")
    for c in f.clusters:
        mark = "[ok]✓[/]" if c.ok else "[bad]✗[/]"
        tail = f"[muted]{escape(c.version)}  {escape(c.server)}[/]" if c.ok else f"[muted]{escape(c.problem[:90])}[/]"
        use = "  [accent]← in use[/]" if c.current else ""
        con.print(f"    {mark} [bold]{escape(c.context)}[/]  {tail}{use}")
    local_down = [c for c in f.clusters if not c.ok and any(h in c.server for h in ("127.0.0.1", "localhost",
                                                                                     "host.docker.internal"))]
    if local_down and not any(c.ok for c in f.clusters):
        con.print("    [muted]· clusters on this machine (kind, minikube, k3d, Docker Desktop) answer only while Docker "
                  "or their VM is running[/]")
    for cc in f.cloud:
        con.print(f"    [read]☁[/] [bold]{cc.cloud}/{escape(cc.name)}[/] [muted]({escape(cc.where)}) not in your "
                  "kubeconfig yet[/]")
    for n in f.cloud_notes:
        con.print(f"    [muted]· {escape(n)}[/]")
    con.print("\n  [bold]metrics[/]")
    if f.metrics:
        con.print(f"    [ok]✓[/] {escape(f.metrics)}")
    elif f.metrics_local:
        con.print(f"    [read]◇[/] Prometheus on this machine at {escape(f.metrics_local)}")
    else:
        con.print("    [muted]· no Prometheus found: Sniffdog still works from the Kubernetes API (no error-rate or "
                  "latency checks, no forecasts)[/]")
    con.print("\n  [bold]models[/]")
    if f.chain:
        con.print(f"    [ok]✓[/] the agent uses [bold]{escape(f.chain[0])}[/]"
                  + (f" [muted](then {escape(', '.join(f.chain[1:]))})[/]" if len(f.chain) > 1 else ""))
    else:
        con.print("    [bad]✗[/] no model yet: the agent needs one (the brief, changes and fixes work without)")
    if f.keys:
        con.print(f"    [muted]· API keys for {escape(', '.join(f.keys))}[/]")
    for lm in f.local:
        con.print(f"    [read]◇[/] {escape(lm.server)} on this machine: "
                  f"{escape(', '.join(short_model(m) for m in lm.models[:4]))}"
                  + (f" [muted](+{len(lm.models) - 4})[/]" if len(lm.models) > 4 else ""))
    con.print("\n  [bold]team[/]")
    if f.team.get("ok"):
        con.print(f"    [ok]✓[/] @{escape(f.team['handle'])} on {escape(f.team['server'])}")
    elif f.team:
        con.print(f"    [bad]✗[/] {escape(f.team['server'])}: {escape(f.team.get('problem', '')[:120])}")
    for h in f.team_hints:
        state = " [ok](answers)[/]" if h.get("ok") else (" [bad](no answer)[/]" if h.get("ok") is False else "")
        con.print(f"    [read]◇[/] a team server in {escape(h['source'])}: {escape(h['server'])}{state}")
    if not f.team and not f.team_hints:
        con.print("    [muted]· solo (teams: Sniffdog Team, https://sniffdog.dev/pricing)[/]")
    if f.alertmanager:
        where = f"{f.team['server']}/api/integrations/alertmanager" if f.team.get("ok") else \
            "your team server's /api/integrations/alertmanager"
        con.print(f"\n  [bold]alerts[/]\n    [read]◇[/] Alertmanager {escape(f.alertmanager)} in the cluster: add a "
                  f"webhook receiver for {escape(where)} and incidents arrive as they fire")
    con.print()


# ── deciding and connecting ──────────────────────────────────────────────────

def _default_file() -> str:
    return (os.getenv("KUBECONFIG") or "").split(os.pathsep)[0] or str(Path.home() / ".kube" / "config")


def choose_cluster(con, f: C.Found, ask: bool) -> str:
    """Returns a sentence about what changed, or ''."""
    current = next((c for c in f.clusters if c.current), None)
    reachable = [c for c in f.clusters if c.ok]
    if current is not None and current.ok and len(reachable) == 1 and not f.cloud:
        return ""  # nothing to choose
    if not f.clusters and not f.cloud:
        return ""
    options: list[tuple[Any, str]] = []
    for c in reachable:
        options.append((("ctx", c), f"✓ {c.context}   {c.version}" + ("   (in use)" if c.current else "")))
    for cc in f.cloud:
        options.append((("cloud", cc), f"☁ add {cc.cloud}/{cc.name} ({cc.where}) to your kubeconfig"))
    for c in f.clusters:
        if not c.ok:
            options.append((("ctx", c), f"✗ {c.context}   (did not answer)"))
    options.append((("keep", None), "keep as it is"))
    default = ("ctx", current) if current is not None and current.ok else (
        ("ctx", reachable[0]) if reachable else ("keep", None))
    choice = pick("Which cluster should Sniffdog use?", options, default) if ask else default
    if not choice or choice[0] == "keep":
        return ""
    kind, item = choice
    if kind == "cloud":
        return _fetch_cloud(con, item)
    c: C.Cluster = item
    same_file = os.path.normcase(os.path.abspath(c.file)) == os.path.normcase(os.path.abspath(_default_file()))
    if c.current:
        return ""
    C.save(kube_context=c.context, kubeconfig="" if same_file else c.file)
    os.environ["SNIFFDOG_KUBE_CONTEXT"] = c.context
    if not same_file:
        os.environ["KUBECONFIG"] = c.file
    return f"Sniffdog now uses cluster [bold]{escape(c.context)}[/] (your kubectl context is unchanged)"


def _fetch_cloud(con, cc: C.CloudCluster) -> str:
    con.print(f"  [muted]running[/] {escape(' '.join(cc.command))}")
    exe = shutil.which(cc.command[0]) or cc.command[0]
    r = subprocess.run([exe, *cc.command[1:]], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        con.print(f"  [bad]✗[/] {escape((r.stderr or r.stdout).strip()[-300:])}")
        return ""
    C.save(kube_context="", kubeconfig="")  # the cloud CLI made it kubectl's current context: follow that
    os.environ.pop("SNIFFDOG_KUBE_CONTEXT", None)
    from backend.harness import kube

    st = kube.cluster_status()
    if st.ok:
        return f"added [bold]{cc.cloud}/{escape(cc.name)}[/] to your kubeconfig, and it answers ({escape(st.version)})"
    return f"added {cc.cloud}/{escape(cc.name)} to your kubeconfig, but it does not answer yet: {escape(st.problem)}"


def choose_model(con, f: C.Found, ask: bool) -> str:
    from . import llm

    locals_ = [(lm, m) for lm in f.local for m in lm.models]
    in_chain = any(s.startswith("local:") for s in f.chain)
    if f.chain and (not locals_ or in_chain):
        return ""
    options: list[tuple[Any, str]] = []
    for lm, m in locals_:
        tag = "  (Sniffdog's own model)" if "bloodhound" in m.lower() else ""
        verb = "add" if f.chain else "use"
        options.append((("local", lm, m), f"{verb} {short_model(m)} on {lm.server}{tag}"
                        + ("  as a fallback when the API is down" if f.chain else "  (nothing leaves this machine)")))
    if not f.chain:
        options.append((("key", None, None), "paste an API key (Anthropic, OpenAI, Groq, Google, OpenRouter)"))
    options.append((("skip", None, None), "not now"))
    best = next((o[0] for o in options if o[0][0] == "local" and "bloodhound" in o[0][2].lower()), None)
    if ask:  # suggested: Sniffdog's own model, else (with nothing yet) the first one found, else nothing
        default = best or (options[0][0] if not f.chain else ("skip", None, None))
        choice = pick("Connect a model?" if not f.chain else "Add a model on this machine?", options, default)
    else:  # --yes: a local model only when there is no model at all (a key is never pasted unasked)
        choice = best or (options[0][0] if not f.chain and locals_ else ("skip", None, None))
    if not choice or choice[0] == "skip":
        return ""
    if choice[0] == "key":
        from . import setup_cli

        return "model connected" if setup_cli.guided(llm.KeyStore(), llm.LLMConfig.load()) else ""
    _, lm, model = choice
    cfg = llm.LLMConfig.load()
    spec = f"local:{model}"
    base = [s for s in (cfg.chain or f.chain) if not s.startswith("local:")]
    cfg.chain = [*base, spec] if base else [spec]
    cfg.local_url = lm.url
    cfg.save()
    llm._LOCAL.clear()
    measured = _measure(con, spec)
    return (f"the agent uses [bold]{escape(model)}[/] on {escape(lm.server)}" if not base else
            f"[bold]{escape(model)}[/] on {escape(lm.server)} is the fallback when the API is down") + measured


def _measure(con, spec: str) -> str:
    """A quick tool-call check of a model just connected (toolcheck.py); '' when it cannot be run."""
    from . import toolcheck

    try:
        from .agent import make_model

        with con.status(f"checking how {spec} calls Sniffdog's tools..."):
            report = toolcheck.probe(make_model(spec), spec)
    except Exception:  # noqa: BLE001 - connecting never fails over a measurement
        return ""
    style = "ok" if report["ok"] == report["of"] else "warn"
    return f" · [{style}]{escape(toolcheck.summary(report))}[/]"


def choose_metrics(con, f: C.Found, ask: bool) -> str:
    if f.metrics or not f.metrics_local:
        return ""
    yes = pick(f"Use the Prometheus on this machine ({f.metrics_local}) for metrics?",
               [(True, "yes"), (False, "no")], True) if ask else True
    if not yes:
        return ""
    C.save(prometheus_url=f.metrics_local)
    os.environ["SNIFFDOG_PROMETHEUS_URL"] = f.metrics_local
    return f"metrics from {escape(f.metrics_local)}"


def choose_team(con, f: C.Found, ask: bool) -> str:
    if f.team or not ask:
        return ""
    joinable = [h for h in f.team_hints if str(h.get("server", "")).startswith("http")]
    if not joinable:
        return ""
    h = joinable[0]
    what = pick(f"Join the team server in {h['source']}?", [("join", "yes: I have an invite (sdi_...)"),
                                                            ("no", "not now")], "join")
    if what != "join":
        return ""
    from . import addons

    if addons.team() is None:
        con.print(f"  [muted]{escape(addons.NO_TEAM)}[/]")
        return ""
    invite = typer.prompt("Paste your invite", hide_input=True).strip()
    try:
        me = addons.need().join(invite, welcome=False)
    except ValueError as e:
        con.print(f"  [bad]✗[/] {escape(str(e))}")
        return ""
    return f"you are [bold]@{escape(me['handle'])}[/] on {escape(me.get('server', ''))}"


def run(*, ask: bool = True, cloud: bool = True, first_run: bool = False) -> list[str]:
    con = kit.console()
    if first_run:
        con.print("\n  [accent]sniffdog[/]  [muted]fixes that prove they work[/]")
        con.print("  [muted]First, a look at what this machine can reach (a few seconds).[/]")
    with con.status("[muted]looking for clusters, metrics, models and your team…[/]", spinner="dots"):
        f = C.discover(cloud=cloud)
    render(con, f)
    done = []
    for step in (choose_cluster, choose_model, choose_metrics, choose_team):
        try:
            said = step(con, f, ask)
        except (KeyboardInterrupt, EOFError):
            said = ""
        if said:
            done.append(said)
            con.print(f"  [ok]✓[/] {said}")
    C.save(ran_at=time.time())
    if not done:
        con.print("  [muted]nothing to change.[/]" if not first_run else "")
    return done


def connect_cmd(yes: bool = typer.Option(False, "--yes", "-y", help="connect the recommended choices, ask nothing"),
                no_cloud: bool = typer.Option(False, "--no-cloud", help="do not ask the AWS, Google or Azure CLIs"),
                as_json: bool = typer.Option(False, "--json", help="what was found, as data")):
    """Find the clusters, metrics, models and team this machine can reach, and connect them."""
    if as_json:
        typer.echo(json.dumps(C.discover(cloud=not no_cloud).to_dict(), indent=2, default=str))
        return
    run(ask=not yes, cloud=not no_cloud)
    kit.console().print("  [muted]next:[/] [accent]sniffdog[/] [muted]opens the home screen ·[/] [accent]sniffdog "
                        "doctor[/] [muted]checks everything in depth[/]\n")
