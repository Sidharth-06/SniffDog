"""`sniffdog brief`: what died in the last day, and why. `sniffdog brief --live`: keep the evidence next time.

The brief is read-only and works with nothing configured: no model, no Prometheus. Each thing that died is told in
the order a person asks about it: what and how often, what changed before it, what it looked like before it died,
its last words, whether it has happened before, and the one thing to do next. A quiet night is a result too.
"""

from __future__ import annotations

import datetime as _dt
import html
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import typer
from rich.markup import escape

from backend.harness import casualties as C

from . import blackbox as B

from . import kit

NOW: Callable[[], float] = time.time
CLIENTS: Callable[[], "kit.Kube"] = lambda: kit.kube(quiet=True)  # noqa: E731 - tests replace it; quiet: the brief
# shows what this machine (and the team) recorded when the cluster cannot be reached, instead of exiting


def _console():
    return kit.console()


def parse_since(text: str) -> float:
    return float(kit.duration(text, 60, 14 * 86400))

def window_words(seconds: float) -> str:
    h = seconds / 3600
    if h < 1:
        return f"Last {round(seconds / 60)} minutes"
    if h <= 48 and abs(h - round(h)) < 1e-9:
        return f"Last {round(h)} hours" if round(h) != 1 else "Last hour"
    days = h / 24
    return f"Last {days:g} days"


# ── gathering ────────────────────────────────────────────────────────────────

@dataclass
class Gathered:
    evidence: C.Evidence
    namespaces: list[str] | None  # None = all (after the system filter)
    scope: str
    workloads: int = 0
    prometheus: str = ""  # label of the Prometheus used, "" when none
    blackbox: bool = False
    blackbox_since: float | None = None
    notes: list[str] = field(default_factory=list)


def _items(obj) -> list[dict]:
    from backend.harness.executors import _api_dict

    return _api_dict(obj).get("items") or []


def choose_namespaces(clients: kit.Kube, names: list[str] | None, all_ns: bool, system: bool) -> tuple[list[str] | None, str, list[str]]:
    """(namespaces or None for all, how to say the scope, notes)."""
    if names:
        return list(dict.fromkeys(names)), ", ".join(names), []
    try:
        listed = [(n.get("metadata") or {}).get("name", "") for n in _items(clients.core.list_namespace())]
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) != 403:
            raise
        from backend.harness.undo import default_namespace

        ns = default_namespace()
        return [ns], ns, [f"your account may not list namespaces, so only {ns} was read (add -n for others)"]
    keep = [n for n in listed if all_ns or system or not C.is_system(n)]
    skipped = len(listed) - len(keep)
    scope = "every namespace" if not skipped else f"{len(keep)} namespaces (system ones skipped; --system adds them)"
    return keep, scope, []


def gather(clients: kit.Kube, namespaces: list[str] | None, since: float, now: float, *, prom=None,
           store: "B.Store | None" = None) -> Gathered:
    ev = C.Evidence()
    wanted = set(namespaces) if namespaces is not None else None
    notes: list[str] = []

    def collect(all_fn, ns_fn) -> list[dict]:
        if wanted is not None and len(wanted) <= 3:
            out = []
            for ns in wanted:
                try:
                    out += _items(ns_fn(ns))
                except Exception as exc:  # noqa: BLE001
                    if getattr(exc, "status", None) == 403:
                        notes.append(f"no permission to read {ns}")
                        continue
                    raise
            return out
        try:
            items = _items(all_fn())
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) != 403 or wanted is None:
                raise
            items = []
            for ns in wanted:
                try:
                    items += _items(ns_fn(ns))
                except Exception:  # noqa: BLE001
                    notes.append(f"no permission to read {ns}")
        return [i for i in items if wanted is None or (i.get("metadata") or {}).get("namespace") in wanted]

    core, apps = clients.core, clients.apps
    ev.pods = collect(core.list_pod_for_all_namespaces, core.list_namespaced_pod)
    ev.events = collect(core.list_event_for_all_namespaces, core.list_namespaced_event)
    try:
        ev.replicasets = collect(apps.list_replica_set_for_all_namespaces, apps.list_namespaced_replica_set)
        ev.deployments = collect(apps.list_deployment_for_all_namespaces, apps.list_namespaced_deployment)
    except Exception:  # noqa: BLE001 - without them the brief still tells what died, just not what changed
        notes.append("rollout history could not be read, so what changed before each death is not shown")
    g = Gathered(ev, namespaces, "", workloads=len(ev.deployments) or len({
        C.owner_of(p, C.rs_owners(ev.replicasets)) for p in ev.pods}), notes=notes)
    if store is not None:
        ev.recorded = store.deaths(since, namespaces)
        ev.recorded_events = store.events(since)
        ev.history = store.deaths(now - 7 * 86400, namespaces)
        summary = store.summary()
        g.blackbox = bool(summary.get("deaths") or summary.get("events") or summary.get("heartbeat"))
        g.blackbox_since = summary.get("started")
    if prom is not None:
        g.prometheus = prom.label
        _prom_evidence(prom, ev, since, now)
    return g


def _prom_query(prom, query: str, at: float | None = None) -> list[dict]:
    return prom.query(query, at)


def _prom_range(prom, query: str, start: float, end: float, step: float) -> list[float | None]:
    return prom.range(query, start, end, step)

def _lv(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"')


def _prom_evidence(prom, ev: C.Evidence, since: float, now: float) -> None:
    window = f"{max(60, int(now - since))}s"
    for r in _prom_query(prom, f"sum by (namespace, pod, container) "
                               f"(increase(kube_pod_container_status_restarts_total[{window}])) > 0.5", now):
        m = r.get("metric") or {}
        ev.prom_restarts[(m.get("namespace", ""), m.get("pod", ""), m.get("container", ""))] = float(r["value"][1])
    for r in _prom_query(prom, "max by (namespace, pod, container, reason) "
                               "(kube_pod_container_status_last_terminated_reason) > 0", now):
        m = r.get("metric") or {}
        ev.prom_reasons[(m.get("namespace", ""), m.get("pod", ""), m.get("container", ""))] = m.get("reason", "")
    for r in _prom_query(prom, "sum by (namespace, pod) (increase(kube_pod_container_status_restarts_total[7d])) > 0.5",
                         now):
        m = r.get("metric") or {}
        key = (m.get("namespace", ""), C.workload_of_pod_name(m.get("pod", "")))
        ev.week_restarts[key] = ev.week_restarts.get(key, 0) + float(r["value"][1])


def _by(us: dict) -> str:
    """' by @priya' when a teammate made the change; nothing when it was you."""
    return f" by @{us['by']}" if us.get("by") else ""


def sniffdog_change(c: C.Casualty, window: float = 6 * 3600) -> dict:
    """The last change Sniffdog itself made to this workload before it first died, and what became of it."""
    from backend.harness import journal

    first = c.first or c.last
    if not first:
        return {}
    j = journal.last_change_before(c.namespace, c.workload, first, window)
    if not j:
        return {}
    later = [e for e in journal.read(j["at"], namespace=c.namespace, workload=c.workload) if e["ref"] == j["ref"]]
    fate = later[-1]["kind"].split(".", 1)[-1] if later and later[-1]["kind"] != j["kind"] else ""
    tool = j["kind"].split(".", 1)[0]
    words = (j["detail"] or {}).get("words") or [j["words"]]
    from .addons import me

    by = j.get("by") or ""
    return {"tool": tool, "ref": j["ref"], "at": j["at"], "minutes_before": (first - j["at"]) / 60,
            "by": by if by and by != me() else "",
            "words": words, "fate": {"armed": "", "auto_undone": "undone automatically"}.get(fate, fate.replace("_", " "))}


def enrich(c: C.Casualty, g: Gathered, clients: kit.Kube, prom) -> None:
    """Add what changed, how it looked, and its last words to one casualty (best effort; nothing here fails it)."""
    c.change = C.change_before(c, g.evidence.replicasets)
    by_us = sniffdog_change(c)
    if by_us:
        c.change = {**c.change, "sniffdog": by_us}
    if prom is not None and c.pods and c.last:
        pod = c.pods[-1]
        sel = f'namespace="{_lv(c.namespace)}",pod="{_lv(pod)}"' + (
            f',container="{_lv(c.container)}"' if c.container else ',container!="",container!="POD"')
        series = _prom_range(prom, f"max(container_memory_working_set_bytes{{{sel}}}) / 1048576",
                             c.last - 3600, c.last, 240)
        limit = c.memory_limit_mi
        if limit is None:
            lim = _prom_query(prom, f'max(kube_pod_container_resource_limits{{{sel},resource="memory"}}) / 1048576',
                              c.last)
            limit = float(lim[0]["value"][1]) if lim else None
        c.memory = C.memory_story(series, limit)
        thr = _prom_query(prom, f"100 * sum(rate(container_cpu_cfs_throttled_periods_total{{{sel}}}[1h])) / "
                                f"sum(rate(container_cpu_cfs_periods_total{{{sel}}}[1h]))", c.last)
        if thr:
            v = float(thr[0]["value"][1])
            c.cpu_throttled_pct = round(v, 0) if v == v and v >= 25 else None
    if not c.last_words and c.container:
        live = {(p.get("metadata") or {}).get("name") for p in g.evidence.pods}
        for pod in reversed(c.pods):
            if pod not in live:
                continue
            try:
                raw = clients.core.read_namespaced_pod_log(pod, c.namespace, container=c.container, previous=True,
                                                           tail_lines=60)
            except Exception:  # noqa: BLE001
                continue
            lines = B.clean_logs(raw)
            if lines:
                c.last_words, c.words_source = lines, "previous logs"
                break


# ── the brief as data ────────────────────────────────────────────────────────

def make_brief(g: Gathered, casualties: list[C.Casualty], minor: list[C.Casualty], *, since: float, now: float,
               window: float) -> dict:
    refs = {c.ref for c in casualties}
    also = C.also_noticed(minor, g.evidence.events + g.evidence.recorded_events, refs, since)
    restarts = sum(c.deaths for c in casualties + minor if c.cause in ("Crash", "OOMKilled"))
    missing = []
    if not g.prometheus:
        missing.append("prometheus")
    if not g.blackbox:
        missing.append("blackbox")
    return {
        "version": 1,
        "context": "",
        "window": {"since": _iso(since), "until": _iso(now), "seconds": int(window), "words": window_words(window)},
        "scope": g.scope,
        "sources": {"api": True, "prometheus": bool(g.prometheus), "prometheus_label": g.prometheus,
                    "blackbox": g.blackbox},
        "casualties": [c.to_dict() for c in casualties],
        "still_dying": sum(1 for c in casualties if c.still_dying),
        "also_noticed": also,
        "totals": {"workloads": g.workloads, "restarts": restarts, "casualties": len(casualties)},
        "missing": missing,
        "notes": g.notes,
    }


def _iso(t: float | None) -> str | None:
    return _dt.datetime.fromtimestamp(t, _dt.timezone.utc).isoformat(timespec="seconds") if t else None


def _clock(t: float | None, now: float) -> str:
    if not t:
        return "?"
    local = _dt.datetime.fromtimestamp(t)
    if now - t < 20 * 3600:
        return local.strftime("%H:%M")
    return local.strftime("%a %H:%M")


def headline(b: dict, context: str) -> str:
    n, dying = len(b["casualties"]), b["still_dying"]
    where = f" on {context}" if context else ""
    soon = len(b.get("heading") or [])
    ahead = "" if not soon else (" 1 thing is heading for trouble." if soon == 1
                                 else f" {soon} things are heading for trouble.")
    if not n:
        t = b["totals"]
        if soon:
            return f"Nothing died in the {b['window']['words'].lower()}{where}, but{ahead[:-1].lower()}."
        return (f"Nothing died in the {b['window']['words'].lower()}{where}. {t['workloads']} workloads, "
                f"{t['restarts']} restarts.")
    things = "1 thing died" if n == 1 else f"{n} things died"
    still = "" if not dying else (", and it is still dying" if n == 1 and dying == 1 else f", {dying} still dying"
                                  if dying > 1 else ", 1 is still dying")
    return f"{b['window']['words']}{where}: {things}{still}.{ahead}"


def _death_word(c: dict) -> str:
    return {"OOMKilled": "kill", "Evicted": "eviction"}.get(c["cause"], "death")


# ── the terminal ─────────────────────────────────────────────────────────────

def _plain_blocks(console) -> bool:
    enc = (getattr(console.file, "encoding", "") or "").lower()
    return bool(enc) and "utf" not in enc


def render_casualty(console, c: dict, now: float, plain: bool = False) -> None:
    """One thing that died: what, how, what changed before it, its last words, and the next step. The brief and
    the home screen (`sniffdog` with no arguments) both show it this way."""
    dot = "[bad]●[/]" if c["still_dying"] else "[change]●[/]"
    when = f"last {_clock(c['last'], now)}" if c.get("last") else ""
    if c["still_dying"] and c.get("dying_now"):
        when = (f"last {_clock(c['last'], now)}, " if c.get("last") and c["cause"] in ("OOMKilled", "Crash")
                else "") + f"{c['dying_now']} now"
    rec = f"   [change]{escape(c['recurrence'])}[/]" if c.get("recurrence") else ""
    console.print(f"  {dot} [bold]{escape(c['ref'])}[/]   {escape(c['headline'])}"
                  f"{', ' + escape(when) if when else ''}{rec}")
    mem = c.get("memory") or {}
    if mem.get("series"):
        spark = C.sparkline(mem["series"], plain=plain)
        limit = f" of {mem['limit_mi']:.0f}Mi" if mem.get("limit_mi") else ""
        before = f"before the last {_death_word(c)}"
        trend = f", {mem['trend']}" if mem.get("trend") == "rising" else ""
        console.print(f"    [muted]memory[/]  [read]{spark}[/] {mem['peak_mi']:.0f}Mi{limit} at peak {before}"
                      f"{trend}")
    if c.get("cpu_throttled_pct"):
        console.print(f"    [muted]cpu[/]     throttled {c['cpu_throttled_pct']:.0f}% of the time in the hour before")
    ch = c.get("change") or {}
    us = ch.get("sniffdog") or {}
    if us:
        mins = us.get("minutes_before") or 0
        gap = f"{mins:.0f} min" if mins < 120 else f"{mins / 60:.1f} h"
        fate = f", {us['fate']}" if us.get("fate") else ""
        console.print(f"    [muted]changed[/] {gap} before the first {_death_word(c)}: "
                      f"{escape(', '.join(us['words'][:3]))} [muted](sniffdog {escape(us['tool'])} "
                      f"{escape(us['ref'])}{escape(_by(us))}{escape(fate)})[/]")
    elif ch.get("words"):
        if ch.get("nothing"):
            console.print(f"    [muted]changed[/] {escape(ch['words'][0])} {_death_word(c)}")
        else:
            mins = ch.get("minutes_before") or 0
            gap = f"{mins:.0f} min" if mins < 120 else f"{mins / 60:.1f} h"
            console.print(f"    [muted]changed[/] {gap} before the first {_death_word(c)}: "
                          f"{escape(', '.join(ch['words'][:4]))}"
                          + (f" [muted](+{len(ch['words']) - 4} more)[/]" if len(ch["words"]) > 4 else ""))
    if c.get("message") and c["cause"] in ("ImagePull", "ConfigError", "Unschedulable", "Evicted", "RolloutStuck"):
        console.print(f"    [muted]says[/]    {escape(c['message'][:160])}")
    words = c.get("last_words") or []
    if words:
        line = C.telling_line(words)
        more = len(words) - 1
        console.print(f'    [muted]last words:[/] "{escape(line[:140])}"' + (f"  [muted](+{more} line{'s' if more != 1 else ''})[/]"
                                                                           if more else ""))
    elif c["cause"] in ("OOMKilled", "Crash"):
        console.print("    [muted]last words: not captured (the pod is gone or Kubernetes dropped them)[/]")
    if c.get("next_step"):
        console.print(f"    [muted]next:[/] [accent]{escape(c['next_step'])}[/]")
        if c.get("next_note"):
            console.print(f"          [muted]{escape(c['next_note'][:180])}[/]")


def render_needs(console, timers: list[dict] | None) -> None:
    """What waits for a person (sniffdog/attention.py), before anything else; nothing when nothing does."""
    try:
        from . import attention

        needs = attention.needs_you(timers=timers)
    except Exception:  # noqa: BLE001 - the brief never fails over this
        return
    if not needs:
        return
    console.print(f"  [warn]needs you ({len(needs)})[/]")
    for n in needs[:5]:
        console.print(f"    [{'bad' if n.urgent else 'warn'}]{'!' if n.urgent else '·'}[/] {escape(n.what)}  "
                      f"[muted]{escape(n.action)}[/]")


def learned_since(since: float) -> list[dict]:
    """Lessons Sniffdog adopted on its own since then (evolve/learn.py), newest first, undone ones left out."""
    try:
        from .evolve import harness

        return [h for h in harness.history() if h.get("when", 0) >= since and not h.get("undone")]
    except Exception:  # noqa: BLE001 - the brief never fails over this
        return []


def render_learned(console, lessons: list[dict]) -> None:
    if not lessons:
        return
    console.print()
    console.print("  [accent]Sniffdog learned[/]  [muted](from incidents that went wrong; press u on it in the home "
                  "screen to undo)[/]")
    for h in lessons[:5]:
        from .evolve import cases

        case = cases.load(h.get("case", "")) if h.get("case") else None
        source = f"  [muted]from: {escape(case.question[:80])}[/]" if case else ""
        console.print(f"    [accent]✦[/] {escape(str(h.get('lesson', ''))[:200])}{source}")


def render(console, b: dict, context: str, now: float, *, timers: list[dict] | None = None,
           story: list[dict] | None = None, full_story: bool = False, live: bool = False) -> None:
    """The brief, in the order a person reads it: the headline, changes still on an undo timer, what died and
    why, what else was noticed, what happened, and what is missing."""
    plain = _plain_blocks(console)
    console.print()
    console.print(f"  [bold]{escape(headline(b, context))}[/]")
    render_needs(console, timers)
    render_timers(console, timers or [])
    render_heading(console, b.get("heading") or [], now, plain)
    if not b["casualties"] and not b.get("heading") and b["window"]["seconds"] >= 6 * 3600:
        console.print("  [ok]A quiet night.[/]")
    for c in b["casualties"]:
        console.print()
        render_casualty(console, c, now, plain)
    if b["also_noticed"]:
        console.print()
        console.print("  [muted]also noticed[/]")
        for line in b["also_noticed"]:
            console.print(f"    [muted]·[/] {escape(line)}")
    render_savings(console, b.get("savings"))
    render_learned(console, learned_since(now - b["window"]["seconds"]))
    render_story(console, story or [], limit=None if full_story else 8, window=b["window"]["seconds"])
    console.print()
    t = b["totals"]
    src = ["the API"] + (["Prometheus"] if b["sources"]["prometheus"] else []) + (
        ["the black box"] if b["sources"]["blackbox"] else [])
    console.print(f"  [muted]{t['workloads']} workloads · {t['restarts']} restarts · {escape(b['scope'] or '')} · "
                  f"read from {', '.join(src)}[/]")
    if any(c.get("lower_bound") for c in b["casualties"]):
        console.print("  [muted]+ means at least: pods older than the window, or already gone, may have died more "
                      "often than Kubernetes still remembers.[/]")
    gaps = []
    if "prometheus" in b["missing"] and b["casualties"]:
        gaps.append("connect Prometheus to see memory before each death and deaths Kubernetes has forgotten "
                    "(SNIFFDOG_PROMETHEUS_URL, or install one in the cluster)")
    uncaptured = sum(1 for c in b["casualties"] if not c.get("last_words") and c["cause"] in ("OOMKilled", "Crash"))
    if uncaptured:
        gaps.append(f"last words were not captured for {uncaptured}: keep [accent]sniffdog brief --live[/] running to "
                    "record them at the moment of death")
    elif "blackbox" in b["missing"] and b["casualties"]:
        gaps.append("[accent]sniffdog brief --live[/] records each death as it happens, so nothing is lost next time")
    for g in gaps if not live else [g for g in gaps if "--live" not in g]:
        console.print(f"  [muted]{g}[/]")
    for n in b.get("notes") or []:
        console.print(f"  [muted]note: {escape(n)}[/]")
    console.print()


# ── one self-contained HTML file ─────────────────────────────────────────────

_CSS = """:root{--bg:#fbfaf7;--fg:#1d1d1b;--muted:#8a8780;--good:#1f8a5b;--bad:#c0392b;--warn:#b7791f;--accent:#10b981;
--card:#fff;--line:#e6e2d9}
@media (prefers-color-scheme:dark){:root{--bg:#16171a;--fg:#e9e7e2;--muted:#8d8b86;--good:#4cc38a;--bad:#ef6b5b;
--warn:#e0a84a;--accent:#34d399;--card:#1e2024;--line:#2c2f35}}
*{box-sizing:border-box}body{background:var(--bg);color:var(--fg);font:15px/1.55 system-ui,-apple-system,"Segoe UI",
sans-serif;margin:0}main{max-width:760px;margin:0 auto;padding:24px 16px}h1{font-size:20px;margin:0 0 4px}
.sub{color:var(--muted);font-size:13px;margin-bottom:20px}.card{background:var(--card);border:1px solid var(--line);
border-radius:10px;padding:14px 16px;margin:12px 0}.card.dying{border-left:4px solid var(--bad)}
.card.dead{border-left:4px solid var(--warn)}.ref{font-weight:600}.what{margin-left:6px}.rec{color:var(--warn);
font-size:13px;margin-left:6px}dl{display:grid;grid-template-columns:max-content 1fr;gap:4px 12px;margin:10px 0 0}
dt{color:var(--muted);font-size:13px}dd{margin:0;overflow-wrap:anywhere}pre{background:var(--bg);border:1px solid
var(--line);border-radius:6px;padding:8px;font-size:12px;overflow-x:auto;white-space:pre-wrap;margin:6px 0 0}
code{font-size:12.5px;background:var(--bg);padding:1px 4px;border-radius:4px;overflow-wrap:anywhere}
svg{width:100%;max-width:320px;height:48px;display:block}.quiet{font-size:18px;color:var(--good)}
ul{padding-left:18px}.foot{color:var(--muted);font-size:12.5px;margin-top:24px}details summary{cursor:pointer;
color:var(--muted);font-size:13px}"""


def _svg(series: list, limit: float | None) -> str:
    vals = [v for v in series if v is not None]
    if not vals:
        return ""
    top = max(vals + ([limit] if limit else [])) or 1.0
    n = max(1, len(series) - 1)
    pts = " ".join(f"{i * 300 / n:.1f},{44 - (v / top) * 40:.1f}" for i, v in enumerate(series) if v is not None)
    lim = (f'<line x1="0" x2="300" y1="{44 - (limit / top) * 40:.1f}" y2="{44 - (limit / top) * 40:.1f}" '
           f'stroke="var(--bad)" stroke-dasharray="4 3" stroke-width="1"/>') if limit else ""
    return (f'<svg viewBox="0 0 300 48" role="img" aria-label="memory before the death">{lim}'
            f'<polyline fill="none" stroke="var(--accent)" stroke-width="2" points="{pts}"/></svg>')


def to_html(b: dict, context: str, now: float) -> str:
    e = html.escape
    cards = []
    for c in b["casualties"]:
        rows = []
        mem = c.get("memory") or {}
        if mem.get("series"):
            limit = f" of {mem['limit_mi']:.0f}Mi" if mem.get("limit_mi") else ""
            rows.append(("memory", f"{_svg(mem['series'], mem.get('limit_mi'))}{mem['peak_mi']:.0f}Mi{e(limit)} at peak "
                                   f"in the hour before the last {_death_word(c)}"))
        ch = c.get("change") or {}
        us = ch.get("sniffdog") or {}
        if us:
            fate = f", {us['fate']}" if us.get("fate") else ""
            rows.append(("changed", e(f"{us.get('minutes_before') or 0:.0f} min before the first {_death_word(c)}: "
                                      + ", ".join(us["words"][:3]) + f" (sniffdog {us['tool']} {us['ref']}{_by(us)}{fate})")))
        elif ch.get("words"):
            mins = ch.get("minutes_before")
            lead = "" if mins is None else f"{mins:.0f} min before the first {_death_word(c)}: "
            rows.append(("changed", e(lead + ", ".join(ch["words"]) + (" " + _death_word(c) if ch.get("nothing") else ""))))
        if c.get("message"):
            rows.append(("says", e(c["message"])))
        words = c.get("last_words") or []
        if words:
            src = "recorded by the black box" if c.get("words_source") == "blackbox" else "from the previous logs"
            rows.append(("last words", f"<code>{e(C.telling_line(words))}</code><details><summary>all {len(words)} "
                                       f"lines ({e(src)})</summary><pre>{e(chr(10).join(words))}</pre></details>"))
        if c.get("next_step"):
            note = f"<br><span class=sub>{e(c['next_note'])}</span>" if c.get("next_note") else ""
            rows.append(("next", f"<code>{e(c['next_step'])}</code>{note}"))
        when = f", last {e(_clock(c.get('last'), now))}" if c.get("last") else ""
        rec = f'<span class="rec">{e(c["recurrence"])}</span>' if c.get("recurrence") else ""
        dl = "".join(f"<dt>{e(k)}</dt><dd>{v}</dd>" for k, v in rows)
        cards.append(f'<section class="card {"dying" if c["still_dying"] else "dead"}"><span class="ref">{e(c["ref"])}'
                     f'</span><span class="what">{e(c["headline"])}{when}</span>{rec}<dl>{dl}</dl></section>')
    quiet = "" if b["casualties"] or b.get("heading") else '<p class="quiet">A quiet night.</p>'
    soon = "".join(f'<section class="card dead"><span class="ref">{e(h["ref"])}</span><span class="what">'
                   f'{e(heading_line(h, now))}</span><dl><dt>next</dt><dd><code>{e(h.get("next_step") or "")}</code>'
                   f'<br><span class=sub>{e(h.get("next_note") or "")}</span></dd></dl></section>'
                   for h in b.get("heading") or [])
    soon = ('<h2 style="font-size:15px;margin-top:20px">Heading for trouble</h2>' + soon) if soon else ""
    also = ("<h2 style='font-size:15px;margin-top:24px'>Also noticed</h2><ul>"
            + "".join(f"<li>{e(x)}</li>" for x in b["also_noticed"]) + "</ul>") if b["also_noticed"] else ""
    t = b["totals"]
    src = ", ".join(["the API"] + (["Prometheus"] if b["sources"]["prometheus"] else [])
                    + (["the black box"] if b["sources"]["blackbox"] else []))
    return (f"<!DOCTYPE html><html lang=en><head><meta charset=utf-8><meta name=viewport content=\"width=device-width,"
            f"initial-scale=1\"><title>{e(headline(b, context))}</title><style>{_CSS}</style></head><body><main>"
            f"<h1>{e(headline(b, context))}</h1><div class=sub>{e(b['window']['since'] or '')} to "
            f"{e(b['window']['until'] or '')} · {e(b['scope'] or '')}</div>{quiet}{soon}{''.join(cards)}{also}"
            f"<p class=foot>{t['workloads']} workloads · {t['restarts']} restarts · read from {e(src)}. Made by "
            f"sniffdog brief; log lines are redacted, env values are never included.</p></main></body></html>")


# ── Slack ────────────────────────────────────────────────────────────────────

def slack_payload(b: dict, context: str, now: float, with_logs: bool = False) -> dict:
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": f"*{_slack(headline(b, context))}*"}}]
    for c in b["casualties"][:10]:
        lines = [f"{':red_circle:' if c['still_dying'] else ':large_orange_circle:'} *{_slack(c['ref'])}*  "
                 f"{_slack(c['headline'])}" + (f", last {_clock(c.get('last'), now)}" if c.get("last") else "")
                 + (f"  _{_slack(c['recurrence'])}_" if c.get("recurrence") else "")]
        mem = c.get("memory") or {}
        if mem.get("peak_mi"):
            lines.append(f"memory peak {mem['peak_mi']:.0f}Mi" + (f" of {mem['limit_mi']:.0f}Mi"
                                                                 if mem.get("limit_mi") else ""))
        ch = c.get("change") or {}
        us = ch.get("sniffdog") or {}
        if us:
            lines.append("changed: " + _slack(", ".join(us["words"][:3])) + f" (sniffdog {us['tool']} `{us['ref']}`"
                         + _slack(_by(us)) + ")")
        elif ch.get("words"):
            lines.append("changed: " + _slack(", ".join(ch["words"][:3])))
        if c.get("next_step"):
            lines.append(f"next: `{_slack(c['next_step'])}`")
        if with_logs and c.get("last_words"):
            lines.append("```" + _slack("\n".join(c["last_words"][-5:]))[:900] + "```")
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)[:2900]}})
    for h in (b.get("heading") or [])[:5]:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": (
            f":warning: *{_slack(h['ref'])}*  {_slack(heading_line(h, now))}"
            + (f"\nnext: `{_slack(h['next_step'])}`" if h.get("next_step") else ""))[:2900]}})
    if len(b["casualties"]) > 10:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                                                        "text": f"+{len(b['casualties']) - 10} more in the full brief"}]})
    if b["also_noticed"]:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": _slack(
            "also noticed: " + "; ".join(b["also_noticed"]))[:2900]}]})
    return {"text": headline(b, context), "blocks": blocks}


def _slack(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def post_slack(url: str, payload: dict) -> tuple[bool, str]:
    import httpx

    try:
        r = httpx.post(url, json=payload, timeout=10)
    except httpx.HTTPError as exc:
        return False, f"Slack did not answer ({type(exc).__name__})"
    if r.status_code != 200:
        return False, f"Slack refused it ({r.status_code} {r.text[:80]})"
    return True, ""


# ── scheduling (prints; installs nothing) ────────────────────────────────────

def schedule_lines(at: str, args: list[str], platform: str | None = None) -> list[str]:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", at.strip())
    if not m:
        raise typer.BadParameter("use a 24-hour time like 08:30")
    hh, mm = int(m.group(1)), int(m.group(2))
    exe = shutil.which("sniffdog") or "sniffdog"
    platform = platform or sys.platform
    if platform == "win32":
        tr = " ".join([f'"{exe}"' if " " in exe else exe, "brief", *args]).replace('"', '\\"')
        return [f'schtasks /Create /SC DAILY /ST {hh:02d}:{mm:02d} /TN "Sniffdog brief" /TR "{tr}"']
    kubeconfig = os.getenv("KUBECONFIG") or str(Path.home() / ".kube" / "config")
    cmd = " ".join(["KUBECONFIG=" + kubeconfig, exe, "brief", *[_sh(a) for a in args]])
    return [f"{mm} {hh} * * * {cmd} >> {Path.home() / '.sniffdog' / 'brief.log'} 2>&1"]


def _sh(a: str) -> str:
    return a if re.fullmatch(r"[\w@%+=:,./-]+", a) else "'" + a.replace("'", "'\\''") + "'"


# ── commands ─────────────────────────────────────────────────────────────────

def _connect() -> kit.Kube:
    try:
        return CLIENTS()
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        kit.fail(exc)


def _prometheus(clients: kit.Kube):
    return kit.metrics(clients)

def _ns_match(names: list[str] | None) -> str:
    if not names or len(names) > 40:
        return ""
    return 'namespace=~"' + "|".join(re.escape(n) for n in names) + '",'


def _merge_max(series: list[list]) -> list:
    """Point-wise max over several series on the same grid (pods of one workload come and go)."""
    out = list(series[0])
    for s in series[1:]:
        for i, v in enumerate(s):
            if v is not None and (out[i] is None or v > out[i]):
                out[i] = v
    return out


def _last_rollout(rs_list: list[dict], ns: str, workload: str) -> tuple[float, str] | None:
    best = None
    for rs in rs_list:
        meta = rs.get("metadata") or {}
        if meta.get("namespace") != ns or not any(r.get("kind") == "Deployment" and r.get("name") == workload
                                                  for r in meta.get("ownerReferences") or []):
            continue
        created = C.ts(meta.get("creationTimestamp"))
        if created and (best is None or created > best[0]):
            cs = ((rs.get("spec") or {}).get("template") or {}).get("spec", {}).get("containers") or []
            tag = (cs[0].get("image") or "").rsplit(":", 1)[-1] if cs else ""
            best = (created, tag)
    return best


def forecast(prom, names: list[str] | None, ev: C.Evidence, now: float) -> list[dict]:
    """Memory and volumes heading for their limit, forecast with the bundled Toto model."""
    from backend.harness import forecast as F

    match = _ns_match(names)
    wanted = set(names) if names else None
    series: list[F.Series] = []

    # memory: the last ~42 hours at 5-minute steps, per workload and container (the most-used pod at each step)
    step, end = 300.0, now - (now % 300)
    start = end - (F.CONTEXT - 1) * step
    use = prom.range_all(f'max by (namespace, pod, container) (container_memory_working_set_bytes{{{match}container!="",'
                         f'container!="POD"}}) / 1048576', start, end, step)
    limits = {}
    for r in prom.query(f'max by (namespace, pod, container) (kube_pod_container_resource_limits{{{match}'
                        f'resource="memory"}}) / 1048576', now):
        m = r.get("metric") or {}
        limits[(m.get("namespace"), C.workload_of_pod_name(m.get("pod", "")), m.get("container"))] = float(r["value"][1])
    grouped: dict[tuple, list] = {}
    for labels, vals in use:
        key = (labels.get("namespace"), C.workload_of_pod_name(labels.get("pod", "")), labels.get("container"))
        if wanted is None or key[0] in wanted:
            grouped.setdefault(key, []).append(vals)
    times = [start + i * step for i in range(F.CONTEXT)]
    for (ns, workload, container), parts in grouped.items():
        lim = limits.get((ns, workload, container))
        vals = _merge_max(parts)
        known = [v for v in vals if v is not None]
        if not lim or not known or max(known) < 0.5 * lim:
            continue  # far below its limit: nothing to warn about
        detail = {}
        roll = _last_rollout(ev.replicasets, ns, workload)
        if roll and roll[0] > start and F.rise_since(vals, times, roll[0], step):
            detail = {"since": f"since {roll[1]}" if roll[1] and roll[1] != "latest" else "since the last rollout",
                      "rollout_at": roll[0]}
        series.append(F.Series("memory", ns, workload, vals, lim, step, end, "Mi", container, detail))

    # volumes: the last ~21 days at 1-hour steps, so the 96-step horizon is four days ahead
    vstep, vend = 3600.0, now - (now % 3600)
    vstart = vend - (F.CONTEXT - 1) * vstep
    used = prom.range_all(f"max by (namespace, persistentvolumeclaim) (kubelet_volume_stats_used_bytes{{{match.rstrip(',')}}})"
                          " / 1073741824", vstart, vend, vstep)
    caps = {}
    for r in prom.query(f"max by (namespace, persistentvolumeclaim) (kubelet_volume_stats_capacity_bytes"
                        f"{{{match.rstrip(',')}}}) / 1073741824", now):
        m = r.get("metric") or {}
        caps[(m.get("namespace"), m.get("persistentvolumeclaim"))] = float(r["value"][1])
    for labels, vals in used:
        key = (labels.get("namespace"), labels.get("persistentvolumeclaim"))
        known = [v for v in vals if v is not None]
        if (wanted is not None and key[0] not in wanted) or not known or not caps.get(key) or \
                max(known) < 0.5 * caps[key]:
            continue
        series.append(F.Series("volume", key[0], key[1], vals, caps[key], vstep, vend, "Gi"))

    out = []
    for h in F.heading_for_trouble(series, now):
        h.next_step, h.next_note = heading_next(h)
        out.append(h.to_dict())
    return out


def _by_workload(rows: list[dict], scale: float, deployments: set[tuple[str, str]], wanted) -> dict:
    """(namespace, deployment, container) -> (max value, number of pods) from an instant query by pod."""
    out: dict[tuple, list] = {}
    for r in rows:
        m = r.get("metric") or {}
        ns, w = m.get("namespace", ""), C.workload_of_pod_name(m.get("pod", ""))
        if (ns, w) not in deployments or (wanted is not None and ns not in wanted):
            continue
        v = float(r["value"][1]) * scale
        if v != v:
            continue
        cur = out.setdefault((ns, w, m.get("container", "")), [0.0, 0])
        cur[0], cur[1] = max(cur[0], v), cur[1] + 1
    return out


def savings(prom, names: list[str] | None, ev: C.Evidence, now: float) -> dict:
    """Workloads that reserve far more than they use over a week, priced, each with the tune that proves a smaller
    size is safe. Requests are what a cluster pays for, so that is what is compared."""
    from backend.harness.pricing import basis, monthly

    match = _ns_match(names)
    wanted = set(names) if names else None
    deps = {((d.get("metadata") or {}).get("namespace", ""), (d.get("metadata") or {}).get("name", ""))
            for d in ev.deployments}
    sel = f'{{{match}container!="",container!="POD"}}'
    req_mem = _by_workload(prom.query(f'max by (namespace, pod, container) (kube_pod_container_resource_requests'
                                      f'{{{match}resource="memory"}})', now), 1 / 1048576, deps, wanted)
    req_cpu = _by_workload(prom.query(f'max by (namespace, pod, container) (kube_pod_container_resource_requests'
                                      f'{{{match}resource="cpu"}})', now), 1000, deps, wanted)
    peak_mem = _by_workload(prom.query(f"max by (namespace, pod, container) (max_over_time("
                                       f"container_memory_working_set_bytes{sel}[7d]))", now), 1 / 1048576, deps, wanted)
    p95_cpu = _by_workload(prom.query(f"max by (namespace, pod, container) (quantile_over_time(0.95, "
                                      f"rate(container_cpu_usage_seconds_total{sel}[5m])[7d:15m]))", now), 1000, deps,
                           wanted)
    items = []
    for key, (req, pods) in req_mem.items():
        peak = (peak_mem.get(key) or [None])[0]
        if not peak or peak >= 0.5 * req:
            continue
        size = max(64, int(round(peak * 1.3 / 32)) * 32)
        per_pod = req - size
        usd = monthly(memory_mib=per_pod * pods)
        if usd >= 3:
            mid = int(round((size + req) / 2 / 32)) * 32
            items.append({"ref": f"{key[0]}/{key[1]}", "container": key[2], "kind": "memory", "request": round(req),
                          "used": round(peak), "pods": pods, "monthly": round(usd, 2),
                          "words": f"reserves {req:.0f}Mi, used at most {peak:.0f}Mi in 7 days",
                          "next_step": f"sniffdog tune {key[0]}/{key[1]} --memory {size}Mi,{mid}Mi,{int(req)}Mi "
                                       "--goal smallest"})
    for key, (req, pods) in req_cpu.items():
        p95 = (p95_cpu.get(key) or [None])[0]
        if not p95 or p95 >= 0.4 * req:
            continue
        size = max(50, int(round(p95 * 1.5 / 50)) * 50)
        usd = monthly(cpu_millicores=(req - size) * pods)
        if usd >= 3:
            mid = int(round((size + req) / 2 / 50)) * 50
            items.append({"ref": f"{key[0]}/{key[1]}", "container": key[2], "kind": "cpu", "request": round(req),
                          "used": round(p95), "pods": pods, "monthly": round(usd, 2),
                          "words": f"reserves {req:.0f}m CPU, uses {p95:.0f}m at the 95th percentile over 7 days",
                          "next_step": f"sniffdog tune {key[0]}/{key[1]} --cpu {size}m,{mid}m,{int(req)}m --goal smallest"})
    items.sort(key=lambda x: -x["monthly"])
    return {"items": items[:8], "total": round(sum(x["monthly"] for x in items), 2), "count": len(items),
            "basis": basis()}


def heading_next(h) -> tuple[str, str]:
    if h.kind == "volume":
        return (f"kubectl -n {h.namespace} describe pvc {h.name}",
                "expand the volume, or find what fills it, before writes start failing")
    if h.since:
        return (f"sniffdog try -- kubectl -n {h.namespace} rollout undo deploy/{h.name}",
                f"memory has been climbing {h.since}; this rolls back to the revision before it, under an undo timer")
    sizes = ",".join(f"{max(32, int(round(h.limit * f / 32)) * 32)}Mi" for f in (1.0, 1.25, 1.5))
    return (f"sniffdog tune {h.namespace}/{h.name} --memory {sizes} --goal smallest",
            "finds the limit it needs on live traffic, before it runs out")


def collect(clients: kit.Kube, window: float, namespace: list[str] | None = None, all_namespaces: bool = False,
            system: bool = False, now: float | None = None) -> tuple[dict, "Gathered"]:
    """The brief as data: what the terminal, --json, --html, Slack, the timeline and the chat agent all show."""
    now = now or NOW()
    start = now - window
    names, scope, notes = choose_namespaces(clients, namespace, all_namespaces, system)
    prom = _prometheus(clients)
    store = B.Store.existing()
    g = gather(clients, names, start, now, prom=prom, store=store)
    g.scope, g.notes = scope, notes + g.notes
    casualties, minor = C.build(g.evidence, start, now, set(names) if names is not None else None)
    for c in casualties:
        enrich(c, g, clients, prom)
        c.next_step, c.next_note = C.next_step(c, metrics=bool(g.prometheus))  # what changed may sharpen it
    b = make_brief(g, casualties, minor, since=start, now=now, window=window)
    b["context"] = clients.context
    b["heading"] = forecast(prom, names, g.evidence, now) if prom is not None else []
    b["savings"] = savings(prom, names, g.evidence, now) if prom is not None else {"items": [], "total": 0, "count": 0}
    if prom is None:
        b["notes"] = list(b.get("notes") or []) + ["no metrics history (no Prometheus), so nothing could be forecast"]
    return b, g

def on_timer(now: float) -> list[dict]:
    """Changes made with `sniffdog try` that are still on their undo timer (on a team, everyone's)."""
    from backend.harness import undo as U

    out = []
    for r in U.all_records(100):
        if r.get("status") != U.ARMED:
            continue
        out.append({"id": r["id"], "namespace": r.get("namespace"), "left": r.get("deadline", 0) - now,
                    "by": r.get("by") or "",
                    "changes": [{"name": c["name"], "words": c.get("words") or []} for c in r.get("changes") or []],
                    "cluster_timer": bool((r.get("cluster_timer") or {}).get("armed"))})
    return out


def render_timers(console, timers: list[dict]) -> None:
    from backend.harness.undo import clock_left

    if not timers:
        return
    from .addons import me

    here = me()
    console.print("\n  [muted]on an undo timer[/]")
    for t in timers:
        what = "; ".join(f"{c['name']}: {', '.join(c['words'])}" for c in t["changes"]) or "-"
        left = (f"[bold]{clock_left(t['left'])}[/] left" if t["left"] > 0 else "[change]past its deadline[/]")
        where = "" if t["cluster_timer"] else "  [muted](in its terminal only)[/]"
        who = f"  [muted]@{escape(t['by'])}[/]" if t.get("by") and t["by"] != here else ""
        console.print(f"    [change]▲[/] {escape(t['id'])}  {escape(t['namespace'] or '')}  {escape(what)}   "
                      f"{left}{where}{who}")
    console.print("    [muted]keep one: sniffdog try keep <id> · undo one: sniffdog try undo <id>[/]")


def _window_words(h: dict, now: float) -> str:
    """`around 14:20 (13:50 to 15:10)`, or `in about 3 days (2 to 5 days)` for slow ones."""
    def far(t):
        return t is not None and t - now > 36 * 3600

    if far(h["at"]):
        def days(t):
            return f"{(t - now) / 86400:.0f}" if t is not None else "4+"
        return f"in about {days(h['at'])} days ({days(h['earliest'])} to {days(h['latest'])} days)"
    if not h["latest"]:
        return f"around {kit.clock(h['at'], now)} (from {kit.clock(h['earliest'], now)})"
    return f"around {kit.clock(h['at'], now)} ({kit.clock(h['earliest'], now)} to {kit.clock(h['latest'], now)})"


def heading_line(h: dict, now: float) -> str:
    what = (f"memory will reach its {h['limit']:.0f}{h['unit']} limit" if h["kind"] == "memory"
            else f"volume will be full ({h['limit']:.0f}{h['unit']})")
    rise = f", +{h['slope_per_hour']:.1f}{h['unit']}/h" if h["slope_per_hour"] > 0 else ""
    return f"{what} {_window_words(h, now)}{rise}{(' ' + h['since']) if h.get('since') else ''}"


def render_heading(console, heading: list[dict], now: float, plain: bool = False) -> None:
    if not heading:
        return
    console.print("\n  [muted]heading for trouble[/]")
    for h in heading:
        console.print(f"    [change]▲[/] [bold]{escape(h['ref'])}[/]   {escape(heading_line(h, now))}")
        spark = C.sparkline(h.get("history") or [], plain=plain)
        if spark:
            console.print(f"      [muted]{h['kind']:<7}[/][read]{spark}[/] {h['now']:.0f}{h['unit']} now, peak "
                          f"{h['peak']:.0f}{h['unit']}")
        if h.get("next_step"):
            console.print(f"      [muted]next:[/] [accent]{escape(h['next_step'])}[/]")
            if h.get("next_note"):
                console.print(f"            [muted]{escape(h['next_note'])}[/]")


def render_savings(console, s: dict | None, limit: int = 3) -> None:
    from backend.harness.pricing import usd

    if not s or not s.get("items"):
        return
    more = s["count"] - min(limit, len(s["items"]))
    console.print(f"\n  [muted]could save[/] [ok]about {usd(s['total'])} a month[/] [muted]across {s['count']} "
                  f"workload{'s' if s['count'] != 1 else ''}, if a smaller size proves safe[/]")
    for x in s["items"][:limit]:
        console.print(f"    [ok]$[/] [bold]{escape(x['ref'])}[/]  {escape(x['words'])}  "
                      f"[muted]≈ {usd(x['monthly'])}/month over {x['pods']} pod{'s' if x['pods'] != 1 else ''}[/]")
        console.print(f"      [muted]prove it:[/] [accent]{escape(x['next_step'])}[/]")
    if more > 0:
        console.print(f"      [muted]+{more} more in --json[/]")
    console.print(f"      [muted]{escape(s['basis'])}[/]")


def render_story(console, rows: list[dict], *, limit: int | None = 8, window: float = 0) -> None:
    """What happened, in order: deaths and everything Sniffdog did (the last few, or all with --timeline)."""
    from rich.padding import Padding
    from rich.table import Table
    from rich.text import Text

    from .addons import me
    from .timeline_cli import MARKS

    if not rows:
        return
    here = me()
    shown = rows[-limit:] if limit else rows
    more = len(rows) - len(shown)
    console.print("\n  [muted]what happened[/]" + (f" [muted](last {len(shown)} of {len(rows)}; --timeline shows all)[/]"
                                                     if more else ""))
    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 1))
    t.add_column(style="muted", no_wrap=True)
    t.add_column(no_wrap=True)
    t.add_column(no_wrap=True)
    t.add_column(overflow="fold")
    day = None
    for e in shown:
        today = time.strftime("%a %b %d", time.localtime(e["at"]))
        if not limit and today != day and window > 20 * 3600:
            t.add_row("", "", Text(today, style="bold"), "")
            day = today
        mark, style, _ = MARKS.get(e["kind"], ("·", "muted", e["kind"]))
        ref = f"  [muted]{escape(e['ref'])}[/]" if e.get("ref") else ""
        who = f"[muted]@{escape(e['by'])}[/] " if e.get("by") and e["by"] != here and e["kind"] != "death" else ""
        t.add_row(kit.clock(e["at"]), Text(mark, style=style), Text(e["workload"] or "", style="bold"),
                  Text.from_markup(who + escape(e["words"]) + ref))
    console.print(Padding(t, (0, 0, 0, 4)))


def brief(
    since: str = typer.Option("24h", "--since", help="how far back: 90m, 24h, 7d"),
    namespace: Optional[list[str]] = typer.Option(None, "--namespace", "-n", help="only these namespaces (repeatable)"),
    all_namespaces: bool = typer.Option(False, "--all-namespaces", "-A", help="every namespace, system ones included"),
    system: bool = typer.Option(False, "--system", help="include kube-system and other system namespaces"),
    timeline: bool = typer.Option(False, "--timeline", help="show everything that happened, in order, not just the "
                                                            "last few events"),
    live: bool = typer.Option(False, "--live", help="stay open and record each death as it happens (its last logs "
                                                    "and events are kept for the next brief)"),
    as_json: bool = typer.Option(False, "--json", help="the brief as JSON"),
    html_file: Optional[Path] = typer.Option(None, "--html", help="also write the brief to one self-contained HTML file"),
    slack: Optional[str] = typer.Option(None, "--slack", help="post it to Slack: 'app' (buttons; sniffdog setup --slack), an "
                                                              "incoming-webhook URL, or 'env' (SNIFFDOG_SLACK_WEBHOOK)"),
    slack_logs: bool = typer.Option(False, "--slack-logs", help="include last log lines in the Slack post"),
    schedule: Optional[str] = typer.Option(None, "--schedule", help="print the line that runs this brief daily at "
                                                                    "HH:MM (installs nothing)"),
    handover: bool = typer.Option(False, "--handover", help="write the shift handover (Markdown): what is still open, "
                                                            "what happened, what is coming"),
    postmortem: Optional[str] = typer.Option(None, "--postmortem", metavar="NAMESPACE/WORKLOAD",
                                             help="draft a blameless postmortem for one workload (Markdown)"),
    out: Optional[Path] = typer.Option(None, "--out", help="with --handover or --postmortem: write it to this file"),
    to: Optional[str] = typer.Option(None, "--to", help="with --handover: deliver it to this teammate (@sam), with "
                                                        "the team's open rooms, questions and running fixes (Team plan)"),
):
    """What happened, and why: what died, what is on an undo timer, and what was changed. Read-only.

    Works with no model and no Prometheus. --live keeps it open and records each death as it happens."""
    from .timeline_cli import events

    console = _console()
    window = parse_since(since)
    if schedule:
        args = [f"--since={since}"] + [f"-n={n}" for n in namespace or []] + (["-A"] if all_namespaces else []) + (
            ["--system"] if system else []) + ([f"--html={html_file}"] if html_file else []) + (
            ["--slack=env"] if slack else []) + (["--slack-logs"] if slack_logs else [])
        lines = schedule_lines(schedule, args)
        where = "Task Scheduler" if sys.platform == "win32" else "your crontab (crontab -e)"
        console.print(f"Add this to {where} to get the brief every day at {schedule}:\n")
        for line in lines:
            console.print(f"  {escape(line)}", soft_wrap=True)
        if not (slack or html_file):
            console.print("\n[muted]Add --slack or --html so the daily brief goes somewhere a person reads it.[/]")
        if slack and slack != "env":
            console.print("\n[muted]The webhook URL is not written into the line: set SNIFFDOG_SLACK_WEBHOOK for the "
                          "job instead (it is a secret).[/]")
        return
    now = NOW()
    timers = on_timer(now)
    story = events(now - window, namespace or None)
    # what was recorded (here, and on a team by everyone) is shown even when the cluster cannot be reached: the
    # client is lazy, so an unreachable cluster fails on the first read as often as on connecting
    status = None
    try:
        clients = CLIENTS()
        status = console.status("[muted]reading what the cluster still remembers…[/]", spinner="dots") \
            if not as_json else None
        if status:
            status.start()
        b, g = collect(clients, window, namespace, all_namespaces, system, now)
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        if status:
            status.stop()
            status = None
        from backend.harness import journal, kube

        problem, fix = kube.explain(exc, context=kube.current_context())
        if as_json:
            typer.echo(json.dumps({"error": problem, "on_timer": timers, "timeline": story}, indent=2, default=str))
            raise typer.Exit(1) from None
        console.print(f"\n  [bad]✗[/] {escape(problem)} [muted]{escape(fix)}[/]")
        console.print("  [muted]Showing only what was recorded"
                      + (" (by you and your team)" if journal.last_read["reached"] else " on this machine") + ".[/]")
        render_timers(console, timers)
        render_story(console, story, limit=None if timeline else 8, window=window)
        console.print()
        raise typer.Exit(1) from None
    finally:
        if status:
            status.stop()
    b["on_timer"], b["timeline"] = timers, story
    casualties = b["casualties"]
    from . import telemetry

    telemetry.event("brief", casualties=len(casualties), still_dying=b["still_dying"], prometheus=bool(g.prometheus),
                    blackbox=g.blackbox)
    if handover or postmortem:
        from . import reports

        md = reports.handover(b, story, timers, clients.context, now) if handover else \
            reports.postmortem(postmortem, b, story, clients.context, now)
        if handover and to:
            from . import addons

            team = addons.team()
            if team is None:
                kit.say_error(addons.NO_TEAM)
            md = (md or "") + team.team_section()
        if md is None:
            kit.say_error(f"nothing was recorded about {escape(postmortem)} in the {escape(b['window']['words'].lower())}. "
                          "Widen the window with --since, or check the name (namespace/workload).")
        if as_json:
            typer.echo(json.dumps({"markdown": md}, indent=2))
        else:
            reports.show(md, out)
        if handover and to:
            try:
                sent = addons.team().post_handover(md, to)
                console.print(f"  [ok]✓[/] handed over to @{escape(sent['to'])} [muted](they see it with "
                              f"`sniffdog room`)[/]")
            except Exception as e:  # noqa: BLE001 - the handover is shown either way
                console.print(f"  [bad]✗[/] not delivered: {escape(str(e))}")
        if slack:
            if _slack_app(slack):
                from . import slack as S

                ok, why = S.post(md[:2900], [S._section(md[:2900])])
            else:
                url = os.getenv("SNIFFDOG_SLACK_WEBHOOK", "") if slack in ("env", "-") else slack
                ok, why = post_slack(url, {"text": md[:39000]})
            console.print("  [ok]✓[/] posted to Slack" if ok else f"  [bad]✗[/] not posted to Slack: {escape(why)}")
        return
    if as_json:
        typer.echo(json.dumps(b, indent=2, default=str))
    else:
        render(console, b, clients.context, now, timers=timers, story=story, full_story=timeline, live=live)
    if html_file:
        html_file.write_text(to_html(b, clients.context, now), encoding="utf-8")
        if not as_json:
            console.print(f"  [ok]✓[/] wrote {escape(str(html_file))} [muted](one file, opens anywhere)[/]")
    if slack and _slack_app(slack):
        from . import slack as S

        text, blocks = S.brief_blocks(b, timers, clients.context, now, with_logs=slack_logs)
        ok, why = S.post(text, blocks)
        if not as_json:
            console.print("  [ok]✓[/] posted to Slack with Keep / Undo / Approve buttons [muted](they work while "
                          "`sniffdog brief --live` runs)[/]" if ok else f"  [bad]✗[/] not posted to Slack: {escape(why)}")
        if not ok:
            raise typer.Exit(1)
    elif slack:
        url = os.getenv("SNIFFDOG_SLACK_WEBHOOK", "") if slack in ("env", "-") else slack
        if not url.startswith("https://"):
            console.print("[red]error:[/] --slack needs an incoming-webhook URL (https://hooks.slack.com/...), or "
                          "--slack env with SNIFFDOG_SLACK_WEBHOOK set.")
            raise typer.Exit(2)
        ok, why = post_slack(url, slack_payload(b, clients.context, now, with_logs=slack_logs))
        if ok and not as_json:
            logs = "with last log lines" if slack_logs else "without log lines (--slack-logs adds them)"
            console.print(f"  [ok]✓[/] posted to Slack: {len(b['casualties'])} "
                          f"{'casualty' if len(b['casualties']) == 1 else 'casualties'}, {logs}")
        elif not ok:
            console.print(f"  [bad]✗[/] not posted to Slack: {escape(why)}")
            raise typer.Exit(1)
    if live and not as_json:
        names, _, _ = kit.guarded(lambda: choose_namespaces(clients, namespace, all_namespaces, system),
                                  clients.context)
        record_live(clients, names, system or all_namespaces)


def _slack_app(value: str | None) -> bool:
    """--slack app, or --slack env with no webhook set but a connected Slack app."""
    from . import slack as S

    if value == "app":
        if not S.configured():
            kit.say_error("Slack is not connected yet: run [accent]sniffdog setup --slack[/] first.", 2)
        return True
    return value in ("env", "-") and not os.getenv("SNIFFDOG_SLACK_WEBHOOK") and S.configured()


def record_live(clients: kit.Kube, namespaces: list[str] | None, system: bool) -> None:
    """Stay open and record each death as it happens: one line per death, a calm status line, Ctrl-C stops."""
    console = _console()
    store = B.Store()
    store.prune()
    scope = B.scope_words(namespaces if namespaces and len(namespaces) <= 4 else None, system)
    started = NOW()
    store.set_meta("started", store.meta("started") or started)

    def on_death(d: dict) -> None:
        kept = len(d.get("logs") or [])
        exit_code = f" (exit {d['exit_code']})" if d.get("exit_code") not in (None, 0) else ""
        console.print(f"    [muted]{kit.clock(d.get('finished') or NOW())}[/] [bad]●[/] "
                      f"[bold]{escape(d['namespace'])}/{escape(d.get('workload') or d['pod'])}[/]  "
                      f"{escape(str(d.get('reason') or 'died'))}{escape(exit_code)}  "
                      f"[muted]{f'{kept} log lines kept' if kept else 'no logs were left to keep'}[/]")

    from . import slack as S

    listener = None
    if S.configured():
        def note(msg: str) -> None:
            console.print(f"    [muted]slack:[/] {escape(re.sub(r'<@[^>]+>', 'someone', msg))[:200]}")

        listener = S.Listener(on_note=note)
        try:
            if listener.start():
                console.print("  [accent]●[/] Slack buttons are live: Keep, Undo and Approve act from the channel")
        except Exception as exc:  # noqa: BLE001 - recording goes on without the buttons
            console.print(f"  [bad]✗[/] Slack buttons are off: {escape(str(exc).splitlines()[0][:160])}")
            listener = None
        _plain_death = on_death

        def on_death(d: dict) -> None:  # noqa: F811 - the same line, and the same news in the channel
            _plain_death(d)
            kept = len(d.get("logs") or [])
            S.post(f"died: {d['namespace']}/{d.get('workload') or d['pod']}", [S._section(
                f":skull: *{S._esc(d['namespace'])}/{S._esc(d.get('workload') or d['pod'])}* "
                f"{S._esc(str(d.get('reason') or 'died'))}" + (f" (exit {d['exit_code']})" if d.get("exit_code") not in
                                                                (None, 0) else "")
                + (f"\n_{kept} log lines kept for the brief_" if kept else ""))])

    rec = B.Recorder(clients.core, clients.apps, store, namespaces, on_death=on_death)
    rec.include_system = system
    rec.start()
    console.print(f"  [accent]●[/] live: recording each death in {escape(scope)} as it happens  [muted]Ctrl-C "
                  "stops · to keep it running: tmux new -d 'sniffdog brief --live'[/]")
    next_prune, next_beat = NOW() + 3600, 0.0
    try:
        with console.status("", spinner="dots") as status:
            while True:
                rec.pump(0.5)
                now = NOW()
                if now >= next_beat:
                    B.heartbeat(store, scope)
                    next_beat = now + 30
                if now >= next_prune:
                    store.prune()
                    next_prune = now + 3600
                problem = f"  [bad]reconnecting: {escape(rec.problem)}[/]" if rec.problem else ""
                status.update(f"[muted]watching for {_since_words(now - started)} · {rec.captured} "
                              f"{'death' if rec.captured == 1 else 'deaths'} recorded[/]{problem}")
    except KeyboardInterrupt:
        pass
    finally:
        rec.stop.set()
        if listener is not None:
            listener.stop()
        B.heartbeat(store, scope)
        from . import telemetry

        telemetry.event("blackbox", hours=round((NOW() - started) / 3600, 2), captured=rec.captured)
        console.print(f"  stopped after {_since_words(NOW() - started)}: {rec.captured} "
                      f"{'death' if rec.captured == 1 else 'deaths'} recorded; the next brief reads them.")


def _since_words(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def register(app: typer.Typer) -> None:
    app.command("brief", rich_help_panel="Start here")(brief)