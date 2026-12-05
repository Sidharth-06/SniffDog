"""`sniffdog tune`: which value of a setting is best, measured on copies that take live traffic.

    sniffdog tune shop/checkout --env POOL_SIZE=10,20,40 --goal p99_latency
    sniffdog tune shop/checkout --memory 256Mi,384Mi,512Mi --goal smallest

Nothing is changed on the workload itself. The copies are always removed, also after Ctrl-C; `sniffdog tune
cleanup` removes any that a killed process left behind. The answer ends with the exact command to roll the winner
out under an undo timer.
"""

from __future__ import annotations

import json
import signal
import time
from pathlib import Path
from typing import Callable, Optional

import typer
from rich.console import Group
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from backend.harness import tune as T


from . import kit

CLIENTS: Callable[[], "kit.Kube"] = lambda: kit.kube()  # noqa: E731 - tests replace it
CLOCK: Callable[[], float] = time.monotonic
SLEEP: Callable[[float], None] = time.sleep
METRICS: Optional[Callable] = None  # tests: a read(entity, metric) function instead of Prometheus


def _console():
    return kit.console()


def _accent() -> str:
    from .ui import ACCENT

    return ACCENT


def _fmt(metric: str, v: float | None) -> str:
    if v is None:
        return "-"
    unit = T.UNITS.get(metric, "")
    if metric == "p99_latency":
        return f"{v:.0f} ms"
    if unit.startswith("%"):
        return f"{v:.2g}%" if v < 10 else f"{v:.0f}%"
    if unit == "Mi":
        return f"{v:.0f}Mi"
    return f"{v:.3g}" + (f" {unit}" if unit else "")


# ── the live table ───────────────────────────────────────────────────────────

class TuneView:
    def __init__(self, tuner: T.Tuner) -> None:
        self.tuner = tuner

    def _against(self, arm: T.Arm, metric: str) -> Text:
        j = arm.judged.get(metric) or {}
        if j.get("effect") is None:
            return Text("collecting", style="muted")
        plan = self.tuner.plan
        down = (plan.direction if metric == plan.goal else T.DIRECTIONS.get(metric, "down")) == "down"
        eff, lo, hi = j["effect"], j["lower"], j["upper"]
        # effect is a benefit; shown as what the metric did, so "-18%" on latency reads as lower
        sign = -1 if down else 1
        word = ("lower" if down else "higher") if eff > 0 else ("higher" if down else "lower")
        style = "ok" if lo > 0 else ("bad" if hi < 0 else "")
        a, b = sorted((sign * lo * 100, sign * hi * 100))
        return Text.assemble((f"{abs(eff) * 100:.0f}% {word}", style or "bold"),
                             (f"  ({a:+.0f}% to {b:+.0f}%)", "muted"))

    def _guards(self, arm: T.Arm) -> Text:
        out = Text()
        for g in self.tuner.plan.guards:
            j = arm.judged.get(g) or {}
            if arm.state == T.HURT and g.replace("_", " ") in arm.reason:
                mark, style = "✗", "bad"
            elif j.get("lower") is not None and j["lower"] > -self.tuner.cfg.margin:
                mark, style = "✓", "ok"
            else:
                mark, style = "·", "muted"
            out.append(f"{mark} ", style=style)
        if arm.restarts:
            out.append(f"↻{arm.restarts}", style="change")
        return out

    def _state(self, arm: T.Arm) -> Text:
        s = arm.state
        goal = self.tuner.plan.goal
        if s == T.MEASURING and goal != "smallest":
            j = arm.judged.get(goal) or {}
            if j.get("effect") is not None:
                s = "ahead" if j["effect"] > 0 else "behind"
            else:
                s = "measuring"
        style = {T.BETTER: "ok", T.SAFE: "ok", T.HURT: "bad", T.NOT_SAFE: "bad", T.NO_BETTER: "muted",
                 "ahead": "accent", "behind": "change"}.get(s, "muted")
        text = f"stopped: {arm.reason}" if arm.state == T.HURT else s
        return Text(text, style=style)

    def __rich__(self):
        tu, plan = self.tuner, self.tuner.plan
        metric = plan.goal if plan.goal != "smallest" else (plan.guards[0] if plan.guards else "")
        t = Table(box=None, header_style="muted", pad_edge=False, padding=(0, 2))
        t.add_column("setting", no_wrap=True)
        t.add_column(metric.replace("_", " ") or "metric", justify="right", no_wrap=True)
        t.add_column("against unchanged", no_wrap=True)
        t.add_column("guards", no_wrap=True)
        t.add_column("state", overflow="fold", min_width=22)
        for arm in plan.arms:
            if arm.setting is None:
                continue
            label = arm.setting.label + (" (now)" if arm.setting.same_as_now else "")
            t.add_row(label, _fmt(metric, arm.now.get(metric)), self._against(arm, metric) if metric else Text(""),
                      self._guards(arm), self._state(arm))
        u = tu.unchanged
        if u is not None:
            t.add_row(Text("unchanged", style="muted"), _fmt(metric, u.now.get(metric)), Text("baseline", style="muted"),
                      Text(""), Text("serving" if u.ready else (u.reason or "starting"), style="muted"))
        left = max(0.0, tu.started + tu.cfg.seconds - CLOCK()) if tu.started else tu.cfg.seconds
        m, s = divmod(int(left), 60)
        foot = Text.assemble((tu.phase, "muted"), "   ", (f"{m}:{s:02d} left", "bold"))
        title = f"[accent]tune[/] {escape(plan.namespace)}/{escape(plan.deployment)}"
        return Panel(Group(t, Text(""), foot), title=title, title_align="left", border_style=_accent(),
                     padding=(0, 1))


# ── helpers ──────────────────────────────────────────────────────────────────

def _store_dir() -> Path:
    from . import backends

    return Path(backends.HOME) / "tune"


def _save(plan: T.Plan, result: T.Result, tuner: T.Tuner) -> Path:
    d = _store_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"tune_{plan.tune_id}.json"
    rec = {"id": plan.tune_id, "at": time.time(), "namespace": plan.namespace, "deployment": plan.deployment,
           "container": plan.container, "goal": plan.goal, "direction": plan.direction, "guards": plan.guards,
           "current": plan.current, "settings": [s.label for s in plan.settings], "alpha_each": plan.alpha(),
           "arms": [{"setting": a.setting.label if a.setting else "unchanged", "state": a.state, "reason": a.reason,
                     "judged": a.judged, "restarts": a.restarts} for a in plan.arms],
           "result": result.to_dict(), "seconds": tuner.cfg.seconds}
    path.write_text(json.dumps(rec, indent=1, default=str), encoding="utf-8")
    return path


def _reader(clients: kit.Kube):
    if METRICS is not None:
        return METRICS, ""
    m = kit.metrics(clients)
    return m, (m.label if m else "")

def _telemetry(arms: int, goal: str, outcome: str) -> None:
    from . import telemetry

    telemetry.event("tune", arms=arms, goal=goal, outcome=outcome)


def _fail(msg: str, code: int = 1) -> None:
    kit.say_error(msg, code)


def cleanup(namespace: Optional[str]) -> None:
    console = _console()
    clients = kit.guarded(CLIENTS)
    from backend.harness.executors import _api_dict

    sel = T.TUNE_LABEL
    try:
        items = _api_dict(clients.apps.list_namespaced_deployment(namespace, label_selector=sel) if namespace
                          else clients.apps.list_deployment_for_all_namespaces(label_selector=sel)).get("items") or []
    except Exception as exc:  # noqa: BLE001
        kit.fail(exc, clients.context)
    if not items:
        console.print("No tuning copies are running" + (f" in {escape(namespace)}." if namespace else "."))
        return
    for d in items:
        meta = d.get("metadata") or {}
        try:
            clients.apps.delete_namespaced_deployment(meta["name"], meta["namespace"], propagation_policy="Background")
            console.print(f"  [ok]✓[/] removed {escape(meta['namespace'])}/{escape(meta['name'])} "
                          f"[muted](a copy of {escape((meta.get('annotations') or {}).get('sniffdog.io/source-deployment', '?'))})[/]")
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) != 404:
                console.print(f"  [bad]✗[/] could not remove {escape(meta['name'])}: {escape(str(exc)[:120])}")


# ── the command ──────────────────────────────────────────────────────────────

def tune(
    target: str = typer.Argument(..., metavar="NAMESPACE/DEPLOYMENT", help="the workload, e.g. shop/checkout; or "
                                                                          "`cleanup [namespace]`"),
    extra: Optional[str] = typer.Argument(None, hidden=True),
    env: Optional[str] = typer.Option(None, "--env", help="NAME=a,b,c: values of one environment variable"),
    memory: Optional[str] = typer.Option(None, "--memory", help="a,b,c: memory limits, e.g. 256Mi,384Mi,512Mi"),
    cpu: Optional[str] = typer.Option(None, "--cpu", help="a,b,c: CPU limits, e.g. 250m,500m,1"),
    goal: str = typer.Option("p99_latency", "--goal",
                             help="the metric to improve, METRIC[:down|up], or `smallest` for the smallest safe size"),
    guard: Optional[list[str]] = typer.Option(None, "--guard", help="a metric that must not get worse (repeatable; "
                                                                    "default error_rate and p99_latency)"),
    for_: str = typer.Option("10m", "--for", help="how long to measure: 2m to 2h"),
    margin: float = typer.Option(5.0, "--margin", help="percent a guard may move before it counts as worse"),
    min_effect: float = typer.Option(2.0, "--min-effect", help="smallest improvement worth calling better, percent"),
    container: Optional[str] = typer.Option(None, "--container", "-c", help="which container (when there are several)"),
    namespace: Optional[str] = typer.Option(None, "--namespace", "-n", help="namespace, if not given as ns/name"),
    yes: bool = typer.Option(False, "--yes", "-y", help="do not ask to confirm the plan (a person is still needed)"),
    as_json: bool = typer.Option(False, "--json", help="print the result as JSON at the end"),
):
    """Test up to four values of one setting on copies taking live traffic, and name the best one."""
    console = _console()
    if target == "cleanup":
        cleanup(extra)
        return
    ns, name = kit.target(target, namespace)
    seconds = kit.duration(for_, 120, 7200)
    try:
        settings = T.parse_settings(env, memory, cpu)
        goal_metric, direction = T.parse_goal(goal)
    except ValueError as e:
        _fail(escape(str(e)), 2)
        return
    if goal_metric == "smallest" and settings[0].dimension == "env":
        _fail("--goal smallest is for --memory or --cpu; for an env setting, name the metric to improve", 2)
    clients = kit.guarded(CLIENTS)
    from backend.harness.executors import _api_dict

    try:
        dep = _api_dict(clients.apps.read_namespaced_deployment(name, ns))
        services = _api_dict(clients.core.list_namespaced_service(ns)).get("items") or []
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            _fail(f"there is no Deployment {escape(name)} in {escape(ns)}. Only Deployments can be tuned for now.")
        kit.fail(exc, clients.context)
    plan, problems = T.plan_tune(dep, services, settings, goal_metric, direction, guard, container)
    if plan is None or problems:
        console.print(f"[red]Not tuning {escape(ns)}/{escape(name)}[/], because:")
        for p in problems:
            console.print(f"  · {escape(p)}")
        _telemetry(len(settings), goal_metric if goal_metric in T.DIRECTIONS or goal_metric == "smallest" else "other",
                   "refused")
        raise typer.Exit(1)

    # metrics: the goal must have data for this workload, guards are kept only where they do
    with console.status("[muted]looking for metrics for this workload…[/]", spinner="dots"):
        read, label = _reader(clients)
        have = T.available_metrics(read, ns, name, list(dict.fromkeys(
            ([goal_metric] if goal_metric != "smallest" else []) + plan.guards))) if read else []
    if read is None:
        _fail("tuning needs per-workload metrics, and no Prometheus was found. Install one in the cluster (for "
              "example kube-prometheus-stack) or set SNIFFDOG_PROMETHEUS_URL.")
    if goal_metric != "smallest" and goal_metric not in have:
        _fail(f"Prometheus{' at ' + escape(label) if label else ''} has no {escape(goal_metric)} for {escape(ns)}/"
              f"{escape(name)}, so there is nothing to judge on. Check that the workload exposes it (e.g. "
              "http_request_duration_seconds for p99 latency), or pick another --goal.")
    dropped = [g for g in plan.guards if g not in have]
    plan.guards = [g for g in plan.guards if g in have]
    if goal_metric == "smallest" and not plan.guards:
        _fail("--goal smallest needs at least one guard with data (error_rate or p99_latency); none has data for "
              "this workload, so no size could ever be called safe.")
    cfg = T.Config(seconds=seconds, margin=margin / 100, min_effect=min_effect / 100)
    tuner = T.Tuner(plan, clients.apps, clients.core, read, cfg, clock=CLOCK, sleep=SLEEP)
    rejected = tuner.dry_run(dep)
    if rejected:
        console.print("[red]The cluster would not accept the copies[/] (server-side dry run):")
        for r in rejected:
            console.print(f"  · {escape(r)}")
        raise typer.Exit(1)

    # the plan, said before anything is created
    if plan.current is not None:
        now_words = f"now: {settings[0].name}={plan.current}" if settings[0].dimension == "env" else \
            f"now: {settings[0].dimension} limit {plan.current}"
    else:
        now_words = f"now: {settings[0].name if settings[0].dimension == 'env' else settings[0].dimension + ' limit'} " \
                    f"{plan.current_note}"
    console.print(f"\n  [bold]{escape(ns)}/{escape(name)}[/]  [muted]{escape(now_words)}[/]")
    console.print(f"  {len(settings) + 1} copies take live traffic next to it: one unchanged, one per setting, "
                  f"each getting about {plan.traffic_share():.0%} of requests, for {seconds // 60} minutes.")
    judged = "the smallest size that does not hurt " + ", ".join(g.replace("_", " ") for g in plan.guards) \
        if goal_metric == "smallest" else f"{goal_metric.replace('_', ' ')} ({direction} is better)"
    console.print(f"  judged on {escape(judged)}; guards: "
                  f"{escape(', '.join(g.replace('_', ' ') for g in plan.guards) or 'none')}, plus restarts and OOM "
                  "kills" + (f" [muted](no data for {escape(', '.join(dropped))})[/]" if dropped else ""))
    console.print("  [muted]The workload itself is not changed. The copies are removed at the end, also on Ctrl-C.[/]")
    from .cli import _can_prompt, _require_person

    _require_person("starting a tune")
    if not yes and _can_prompt() and not typer.confirm("  start?", default=False):
        console.print("  [muted]not started; nothing was created[/]")
        raise typer.Exit(0)

    from backend.harness import journal

    journal.write("tune.started", f"tuning {', '.join(s.label for s in settings)} on {len(settings) + 1} copies taking live "
                  f"traffic, judged on {judged}", ref=f"tune_{plan.tune_id}", namespace=ns, workload=name,
                  context=clients.context)
    view = TuneView(tuner)
    result: T.Result | None = None
    outcome = "interrupted"
    removed: list[str] = []
    try:
        from rich.live import Live

        with Live(view, console=console, refresh_per_second=2, transient=False) as live:
            tuner.on_tick = lambda _t: live.update(view)
            result = tuner.run(dep)
            outcome = result.outcome if result.outcome != "failed" else "cant_tell"
    except KeyboardInterrupt:
        console.print("  [change]stopped[/]: removing the copies…")
    finally:
        old = signal.getsignal(signal.SIGINT)
        try:
            signal.signal(signal.SIGINT, signal.SIG_IGN)  # a second Ctrl-C must not leave copies behind
        except ValueError:
            old = None
        try:
            removed = tuner.cleanup()
        finally:
            if old is not None:
                signal.signal(signal.SIGINT, old)
    _telemetry(len(settings), goal_metric if goal_metric in T.DIRECTIONS or goal_metric == "smallest" else "other",
               "winner" if outcome == "winner" else outcome)
    left = [r for r in removed if r.startswith("could not")]
    if result is None:
        console.print(f"  [muted]{len(removed) - len(left)} copies removed; no result (stopped early).[/]")
        for r in left:
            console.print(f"  [bad]✗[/] {escape(r)}. Run [accent]sniffdog tune cleanup {escape(ns)}[/].")
        raise typer.Exit(130)
    path = _save(plan, result, tuner)
    journal.write("tune.result", result.sentence, ref=f"tune_{plan.tune_id}", namespace=ns, workload=name,
                  detail={"outcome": result.outcome, "rollout": result.rollout}, context=clients.context)
    if as_json:
        typer.echo(json.dumps({"id": plan.tune_id, **result.to_dict(), "record": str(path)}, indent=2))
    else:
        console.print(final_card(plan, result, tuner))
    for r in left:
        console.print(f"  [bad]✗[/] {escape(r)}. Run [accent]sniffdog tune cleanup {escape(ns)}[/].")
    if not left and not as_json:
        console.print(f"  [muted]all {len(plan.arms)} copies removed · record: {escape(str(path))}[/]")


def final_card(plan: T.Plan, r: T.Result, tuner: T.Tuner) -> Panel:
    style = {"winner": "ok", "none": "", "cant_tell": "change", "failed": "bad"}.get(r.outcome, "")
    body: list = [Text(r.sentence, style=f"bold {style}".strip())]
    if r.indistinguishable:
        body.append(Text(f"{', '.join(r.indistinguishable)} did about as well as each other; the one closest to what "
                         "you run now is named, so the change is the smallest.", style="muted"))
    rows = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
    rows.add_column(style="muted", no_wrap=True)
    rows.add_column(overflow="fold")
    for arm in plan.arms:
        if arm.setting is None:
            continue
        words = f"stopped: {arm.reason}" if arm.state == T.HURT else arm.state + (f" ({arm.reason})" if arm.reason else "")
        rows.add_row(arm.setting.label + ("  (same as now)" if arm.setting.same_as_now else ""), escape(words))
    body += [Text(""), rows]
    if r.noise_warning:
        body += [Text(""), Text("⚠ " + r.noise_warning, style="change")]
    if r.rollout:
        body += [Text(""), Text("Roll it out with an undo timer:", style="muted"), Text("  " + r.rollout, style="accent")]
    if r.limits:
        body += [Text(""), Text("Limits: " + "; ".join(r.limits) + ".", style="muted")]
    colour = {"ok": _accent(), "bad": "red", "change": "yellow"}.get(style, "white")
    return Panel(Group(*body), title=f"[accent]tune[/] {escape(plan.namespace)}/{escape(plan.deployment)}",
                 title_align="left", border_style=colour, padding=(1, 2))


def register(app: typer.Typer) -> None:
    app.command("tune", rich_help_panel="Changes")(tune)
