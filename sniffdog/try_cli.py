"""`sniffdog try -- <command>`: any change to a Deployment gets an undo timer.

    sniffdog try -- kubectl -n shop set env deploy/checkout POOL_SIZE=40

runs the command, finds what it changed, arms an undo in the cluster (it fires even if this terminal closes), and
watches the rollout and the metrics. `k` keeps the change, `u` undoes it now, `+` gives five more minutes. A change
that crash-loops, gets OOMKilled or clearly hurts errors or latency is undone at once, with the reason.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
import time
from typing import Callable, Optional

import typer
from rich.console import Group
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from backend.harness import undo as U

from . import kit

NOW: Callable[[], float] = time.time
SLEEP: Callable[[float], None] = time.sleep
POLL_SECONDS = 5.0


def clients_for(context: Optional[str] = None) -> U.Clients:
    """The undo timer's clients, from the one shared cluster connection."""
    k = kit.kube(context)

    def version() -> str:
        from backend.harness import kube as kb

        try:
            return str(kb.get_json(k.api, "/version").get("gitVersion") or "")
        except Exception:  # noqa: BLE001
            return ""

    return U.Clients(apps=k.apps, core=k.core, batch=k.batch, rbac=k.rbac, version=version, context=k.context,
                     api=k.api)


CLIENTS: Callable[[Optional[str]], U.Clients] = clients_for  # tests replace it


def _console():
    return kit.console()


def _accent() -> str:
    from .ui import ACCENT

    return ACCENT


def _metrics_for(context: Optional[str]):
    m = kit.metrics(kit.kube(context))
    return m, (m.label if m else "")


def _me() -> str:
    from .addons import me

    return me()


def _team_on() -> bool:
    from .addons import active

    return active()


def _journal(record: dict, kind: str, words: str) -> None:
    """One journal line per changed Deployment, so the brief and the timeline find it by workload."""
    from backend.harness import journal

    for c in record.get("changes") or []:
        journal.write(kind, words, ref=record["id"], namespace=record["namespace"], workload=c["name"],
                      detail={"words": c.get("words"), "kind": c.get("kind")}, context=record.get("context", ""))

_ENDED = {U.KEPT: "kept", U.UNDONE: "undone", U.AUTO_UNDONE: "undone automatically", U.EXPIRED: "time ran out",
          U.FAILED: "the undo failed"}


def _finish(record: dict, status: str, reason: str = "", now: float | None = None) -> dict:
    """Close a change, and say so in the journal."""
    out = U.finish(record, status, reason, now)
    words = _ENDED.get(status, status) + (f": {reason}" if reason and status != U.KEPT else "")
    if status == U.EXPIRED and record.get("reverted") is False:
        words = "time ran out and nothing undid it: " + reason
    _journal(record, f"try.{status}", words)
    return out

# ── single keys, without Enter ───────────────────────────────────────────────

class Keys:
    """Reads one key at a time from a real terminal; reads nothing when there is none."""

    def __init__(self, enabled: bool) -> None:
        self.enabled, self._old = enabled, None

    def __enter__(self) -> "Keys":
        if self.enabled and sys.platform != "win32":
            try:
                import termios
                import tty

                fd = sys.stdin.fileno()
                self._old = termios.tcgetattr(fd)
                tty.setcbreak(fd)
            except Exception:  # noqa: BLE001
                self.enabled = False
        return self

    def __exit__(self, *exc) -> None:
        if self._old is not None:
            import termios

            with contextlib.suppress(Exception):
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old)

    def poll(self) -> str | None:
        if not self.enabled:
            return None
        return read_key()


def read_key() -> str | None:
    """One pending key press, or None (never waits)."""
    if sys.platform == "win32":
        import msvcrt

        if not msvcrt.kbhit():
            return None
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):  # arrows and function keys come as two characters
            msvcrt.getwch()
            return None
        return ch
    import select

    ready, _, _ = select.select([sys.stdin], [], [], 0)
    if not ready:
        return None
    return os.read(sys.stdin.fileno(), 1).decode("utf-8", "ignore") or None


def key_action(key: str | None) -> str | None:
    return {"k": "keep", "K": "keep", "u": "undo", "U": "undo", "+": "extend", "=": "extend",
            "q": "leave", "Q": "leave"}.get(key or "")


# ── the live view ────────────────────────────────────────────────────────────

def _bar(fraction: float, width: int = 24) -> Text:
    fraction = max(0.0, min(1.0, fraction))
    filled = round(fraction * width)
    style = "ok" if fraction > 0.5 else ("change" if fraction > 0.2 else "bad")
    return Text.assemble(("█" * filled, style), ("░" * (width - filled), "muted"))


class TryView:
    """The panel a person watches while a change is on its timer."""

    def __init__(self, record: dict, changes: list[U.Change], before: dict, interactive: bool) -> None:
        self.record, self.changes, self.before, self.interactive = record, changes, before, interactive
        self.health: U.Health | None = None
        self.rules: U.Rules | None = None
        self.note = ""  # one line about what just happened (extended, kept elsewhere...)
        self.auto = True

    def _health_line(self) -> Text:
        h, r = self.health, self.rules
        if h is None:
            return Text("first reading in a few seconds…", style="muted")
        if h.oom_kills:
            return Text("a new pod was OOMKilled", style="bad")
        if h.waiting:
            reason = max(h.waiting, key=h.waiting.get)
            since = r._stuck_since if r and r._stuck_since is not None else h.at
            stuck = h.at - since
            tail = (f"  undoing at {U.human_duration(U.STUCK_SECONDS)} unless it recovers" if self.auto
                    else "  (automatic undo is off)")
            return Text.assemble((f"{h.waiting[reason]} new pod{'s' if h.waiting[reason] > 1 else ''} in {reason} "
                                  f"for {U.human_duration(stuck)}", "bad"), (tail, "muted"))
        if h.progress_deadline:
            return Text("the rollout passed its progress deadline", style="bad")
        worse = [(n, m, c) for (n, m), c in (r._worse.items() if r else []) if c]
        if worse:
            n, m, c = worse[0]
            return Text.assemble((f"{U.metric_label(m)} of {n} is worse than before", "change"),
                                 (f"  {c}/{U.WORSE_READINGS} readings" + ("; undoes at the last" if self.auto else ""),
                                  "muted"))
        done = all(v.get("done") for v in h.rollout.values()) if h.rollout else False
        return Text("healthy so far" if done else "rolling out, nothing wrong so far", style="ok" if done else "muted")

    def __rich__(self):
        rec = self.record
        left = rec["deadline"] - NOW()
        total = max(1.0, rec["deadline"] - rec["armed_at"])
        t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
        t.add_column(style="muted", no_wrap=True, min_width=11)
        t.add_column(overflow="fold")
        for c in self.changes:
            t.add_row("changed", Text.assemble((c.ref, "bold"), "  ", ", ".join(c.words)))
        t.add_row("", "")
        t.add_row("time left", Text.assemble(_bar(left / total), "  ", (U.clock_left(left), "bold")))
        h = self.health
        if h is not None and h.rollout:
            for name, ro in h.rollout.items():
                label = "rollout" if len(h.rollout) == 1 else f"rollout {name}"
                mark = ("✓", "ok") if ro["done"] else ("…", "muted")
                t.add_row(label, Text.assemble(f"{ro['updated']}/{ro['desired']} updated, {ro['available']} available  ",
                                               mark))
        if h is not None:
            t.add_row("restarts", Text(f"{h.restarts} since the change", style="bad" if h.restarts else ""))
            for name in [c.name for c in self.changes]:
                for m in U.WATCHED_METRICS:
                    now_v = (h.metrics.get(name) or {}).get(m)
                    was = (self.before.get(name) or {}).get(m)
                    if now_v is None and was is None:
                        continue
                    label = U.metric_label(m) + (f" {name}" if len(self.changes) > 1 else "")
                    worse = self.rules is not None and self.rules.worse(name, m, now_v)
                    t.add_row(label, Text.assemble((U.fmt_metric(m, now_v), "bad" if worse else "bold"),
                                                   (f"   ({U.fmt_metric(m, was)} before)" if was is not None
                                                    else "   (no reading from before)", "muted")))
        t.add_row("health", self._health_line())
        t.add_row("", "")
        t.add_row("undo", Text(timer_sentence(rec), style="muted"))
        if self.note:
            t.add_row("", Text(self.note, style="accent"))
        if self.interactive:
            keys = Text.assemble(("k", "accent"), " keep   ", ("u", "accent"), " undo now   ", ("+", "accent"),
                                 " 5 more minutes   ", ("q", "accent"), " stop watching")
            t.add_row("", keys)
        return Panel(t, title=f"[accent]undo timer[/] {escape(rec['id'])}", title_align="left",
                     border_style=_accent(), padding=(0, 1))


def _utc(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%H:%M UTC")


def timer_sentence(rec: dict) -> str:
    when = _utc(rec["deadline"])
    if (rec.get("cluster_timer") or {}).get("armed"):
        return f"armed in the cluster: reverts at {when} unless you keep it, even if this terminal closes"
    why = (rec.get("cluster_timer") or {}).get("why_not") or ""
    return f"in this terminal only: reverts at {when} while it stays open" + (f" ({why})" if why else "")


# ── the commands ─────────────────────────────────────────────────────────────

def _connect(context: Optional[str]) -> U.Clients:
    try:
        return CLIENTS(context)
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        kit.fail(exc, context or "")


def _read(console, fn, context: str = ""):
    return kit.guarded(fn, context)

def _resolve(argv: list[str]) -> list[str]:
    """The program as Windows needs it (kubectl.exe, helm.cmd...); unchanged elsewhere."""
    found = shutil.which(argv[0])
    return [found or argv[0], *argv[1:]]


def _telemetry(outcome: str, cluster_timer: bool, detached: bool) -> None:
    from . import telemetry

    telemetry.event("try", outcome=outcome, cluster_timer=cluster_timer, detached=detached)


def try_cmd(
    command: Optional[list[str]] = typer.Argument(None, metavar="[-- COMMAND... | keep [ID] | undo [ID]]",
                                                 help="the command that makes the change; or keep/undo a change; "
                                                      "nothing lists recent changes"),
    for_: str = typer.Option("10m", "--for", help="how long until it reverts unless kept: 90s, 10m, 2h (1m to 24h)"),
    namespace: Optional[str] = typer.Option(None, "--namespace", "-n",
                                            help="where to look for changes (default: the command's -n, else the "
                                                 "context's namespace)"),
    detach: bool = typer.Option(False, "--detach", help="arm the undo and return at once (for scripts and agents)"),
    no_auto: bool = typer.Option(False, "--no-auto", help="only the timer: never undo because of health"),
    no_cluster_timer: bool = typer.Option(False, "--no-cluster-timer",
                                          help="keep the timer in this terminal only (nothing is created in the "
                                               "cluster)"),
    force: bool = typer.Option(False, "--force", help="with undo: undo even though the Deployment changed again since"),
    as_json: bool = typer.Option(False, "--json", help="with no command: recent changes as JSON"),
):
    """Make a change with an undo timer: it reverts by itself unless you keep it.

    sniffdog try -- kubectl -n shop set env deploy/checkout POOL_SIZE=40   (run it, watch it, k keeps, u undoes)
    sniffdog try                    (recent changes and what became of them)
    sniffdog try keep [ID]          (keep one; a person, at a terminal)
    sniffdog try undo [ID]          (undo one now; anyone, agents included)
    """
    console = _console()
    argv = [a for a in command if a != "--"] if command and command[0] == "--" else list(command or [])
    if not argv:
        return changes_cmd(as_json=as_json, limit=20)
    rest = [a for a in argv[1:] if a != "--force"]
    if argv[0] in ("keep", "undo") and ("--help" in argv or "-h" in argv):
        doc = (keep if argv[0] == "keep" else undo_cmd).__doc__ or ""
        console.print(f"[bold]sniffdog try {argv[0]} [ID][/]" + (" [--force]" if argv[0] == "undo" else "")
                      + f"\n\n{escape(doc.strip())}\n\nLeft out, ID is your change on a timer (with several, you pick "
                      "one). Tab completes the ids.")
        return
    if argv[0] in ("keep", "undo") and len(rest) <= 1:
        change_id = rest[0] if rest else None
        return keep(change_id) if argv[0] == "keep" else undo_cmd(change_id, force=force or "--force" in argv)
    seconds = kit.duration(for_, U.MIN_SECONDS, U.MAX_SECONDS)
    target = U.command_target(argv)
    if target["all_namespaces"] and not namespace:
        console.print("[red]error:[/] the command works on every namespace, and the undo timer watches one. Run it "
                      "per namespace, or say which one with --namespace.")
        raise typer.Exit(2)
    ctx = target["context"]
    clients = _connect(ctx)
    ns = namespace or target["namespace"] or U.default_namespace(ctx)
    shown = U.mask_command(argv)

    if detach and not no_cluster_timer:
        allowed, missing = U.may_arm(clients, ns)
        if allowed is False:
            console.print(f"[red]error:[/] --detach needs the undo timer in the cluster, and {escape(missing)}. "
                          "Nothing was run. Run without --detach to keep the timer in this terminal, or ask for "
                          "those permissions.")
            raise typer.Exit(1)
    if detach and no_cluster_timer:
        console.print("[red]error:[/] --detach with --no-cluster-timer would leave nothing to undo the change. "
                      "Nothing was run.")
        raise typer.Exit(2)

    before = _read(console, lambda: U.snapshot(U.list_deployments(clients, ns)), clients.context)
    before_other = _read(console, lambda: U.snapshot_others(clients, ns), clients.context)
    metrics, prom_label = (None, "") if detach else _metrics_for(ctx)
    named = U.named_deployments(argv) or (list(before) if len(before) <= 6 else [])
    watcher_pre = U.Watcher(clients, ns, [], NOW(), metrics)
    levels = watcher_pre.baseline([n for n in named if n in before]) if metrics else {}

    console.print(f"  [muted]running[/]  {escape(shown)}")
    started = NOW()
    try:
        code = subprocess.call(_resolve(argv))
    except FileNotFoundError:
        console.print(f"[red]error:[/] {escape(argv[0])} was not found on PATH. Nothing ran, nothing changed.")
        raise typer.Exit(127) from None
    except KeyboardInterrupt:
        code = 130

    after = _read(console, lambda: U.snapshot(U.list_deployments(clients, ns)), clients.context)
    changes = U.diff(before, after) + U.diff_others(before_other,
                                                   _read(console, lambda: U.snapshot_others(clients, ns), clients.context))
    # a changed ConfigMap reaches its readers when they restart: watch the Deployments that read it
    readers = sorted({d for c in changes if c.resource == "configmap"
                      for d in U.dependents(c.name, [{"metadata": {"name": n}, "spec": {"template": e["template"]}}
                                                     for n, e in after.items()])})
    if not changes:
        if code != 0:
            console.print(f"  [bad]✗[/] the command failed (exit {code}) and changed nothing it covers in {escape(ns)}. "
                          "Nothing to undo.")
            _telemetry(U.FAILED, False, detach)
            raise typer.Exit(code)
        console.print(f"  [ok]✓[/] ran  [muted]{escape(shown)}[/]")
        console.print(f"  nothing to undo: nothing changed in [bold]{escape(ns)}[/]. "
                      f"[muted]{U.COVERAGE}[/]")
        if target["helm"]:
            console.print("  [muted]For a Helm release, `helm rollback <release>` is the complete undo.[/]")
        _telemetry(U.NO_CHANGE, False, detach)
        return

    # metrics of what changed but was not named: read now, before new pods take traffic (the windows lag)
    if metrics:
        missing = [n for n in [c.name for c in changes if c.resource == "deployment" and c.kind != "deleted"] + readers
                   if n not in levels]
        levels.update(watcher_pre.baseline(missing))
    rid = U.new_id()
    deadline = NOW() + seconds
    record = {"id": rid, "created": started, "armed_at": NOW(), "deadline": deadline, "seconds": seconds,
              "command": shown, "namespace": ns, "context": clients.context or ctx or "", "status": U.ARMED,
              "reason": "", "exit_code": code, "detached": detach, "auto": not no_auto, "helm": target["helm"],
              "changes": [c.to_dict() for c in changes], "before_metrics": levels,
              "after_generation": {n: e.get("generation") for n, e in after.items()
                                   if n in {c.name for c in changes}},
              "cluster_timer": {"armed": False, "why_not": "", "objects": []}, "watch_also": readers}
    if no_cluster_timer:
        record["cluster_timer"]["why_not"] = "--no-cluster-timer"
    else:
        armed, why, objects = U.arm_cluster_timer(clients, rid, ns, changes, deadline, shown)
        record["cluster_timer"] = {"armed": armed, "why_not": why, "objects": objects,
                                   "cronjobs": [o.split("/", 1)[1] for o in objects if o.startswith("CronJob/")]}
    U.save(record)
    try:  # the channel hears about it, with Keep / Undo (best effort: never fails the change)
        from . import slack

        slack.post_change(record)
    except Exception:  # noqa: BLE001
        pass
    _journal(record, "try.armed", f"{shown}: " + "; ".join(f"{c.ref} {', '.join(c.words)}" for c in changes)
             + (" (on an undo timer in the cluster)" if record["cluster_timer"]["armed"] else " (undo timer in the terminal)"))

    mark = "[ok]✓[/]" if code == 0 else f"[change]⚠[/] [muted](the command failed with exit {code}, but it " \
                                        "changed something)[/]"
    console.print(f"  {mark} ran  [muted]{escape(shown)}[/]")
    for c in changes:
        console.print(f"  [change]changed[/]  {escape(c.ref)}   {escape(', '.join(c.words))}")
    if readers:
        console.print(f"  [muted]watching {escape(', '.join(readers))}, which read the changed ConfigMap (they see it "
                      "when their pods restart)[/]")
    for c in changes:
        if c.resource == "deployment" and c.kind == "deleted" and record["cluster_timer"]["armed"]:
            console.print(f"  [muted]{escape(c.ref)} was deleted: only this terminal can recreate it "
                          "(the cluster timer covers the others)[/]")
    if target["helm"]:
        console.print("  [muted]Helm's own release record is not rolled back by this; `helm rollback <release>` is "
                      "the complete undo.[/]")
    console.print(f"  [muted]undo {escape(timer_sentence(record))}.[/]")

    if detach:
        if not record["cluster_timer"]["armed"]:
            console.print(f"  [bad]the cluster timer could not be armed[/] ({escape(record['cluster_timer']['why_not'])}"
                          "), so this terminal stays and keeps the timer instead of detaching.")
        else:
            console.print(f"\n  id        [bold]{rid}[/]")
            console.print(f"  keep it   [accent]sniffdog try keep {rid}[/]   [muted]a person, at a terminal[/]")
            console.print(f"  undo now  [accent]sniffdog try undo {rid}[/]")
            console.print("  [muted]Detached, so nothing watches its health; only the timer guards it.[/]")
            _telemetry("detached", True, True)
            return

    outcome = watch(record, changes, clients, metrics, prom_label, auto=not no_auto)
    _telemetry(outcome, bool(record["cluster_timer"]["armed"]), detach)
    if outcome in (U.AUTO_UNDONE,):
        raise typer.Exit(3)


def watch(record: dict, changes: list[U.Change], clients: U.Clients, metrics, prom_label: str, *, auto: bool) -> str:
    """Watch until kept, undone or out of time; returns the outcome."""
    from .cli import _can_prompt

    console = _console()
    ns = record["namespace"]
    watcher = U.Watcher(clients, ns, changes, record["armed_at"], metrics, also=record.get("watch_also"))
    view = TryView(record, changes, record.get("before_metrics") or {}, interactive=_can_prompt())
    view.rules, view.auto = U.Rules(record.get("before_metrics") or {}), auto
    if not metrics:
        console.print("  [muted]no Prometheus found: watching the rollout, restarts and OOM kills, not error rate or "
                      "latency[/]")
    elif prom_label:
        console.print(f"  [muted]metrics from {escape(prom_label)}[/]")
    next_read, last_line = 0.0, 0.0
    action, reason = None, ""

    def tick() -> tuple[str | None, str]:
        nonlocal next_read
        now = NOW()
        stored = U.load(record["id"]) or record
        if stored.get("status") != U.ARMED:
            return "elsewhere", stored.get("status", "")
        if stored.get("deadline") != record["deadline"]:
            record["deadline"] = stored["deadline"]
        if now >= next_read:
            next_read = now + POLL_SECONDS
            try:
                view.health = watcher.read(now)
            except Exception as exc:  # noqa: BLE001 - one failed read is not a reason to undo
                view.note = f"could not read the cluster this time ({U._first_line(exc)})"
            else:
                why = view.rules.check(view.health)
                if why and auto:
                    return "auto", why
        if now >= record["deadline"]:
            return "expired", "nobody kept it before the deadline"
        return None, ""

    interactive = view.interactive
    try:
        if interactive:
            from rich.live import Live

            with Keys(True) as keys, Live(view, console=console, refresh_per_second=4, transient=False) as live:
                while action is None:
                    act = key_action(keys.poll())
                    if act == "keep":
                        action, reason = "keep", ""
                        break
                    if act == "undo":
                        action, reason = "undo", "undone by you"
                        break
                    if act == "leave":
                        action = "leave"
                        break
                    if act == "extend":
                        extend(record, U.EXTEND_SECONDS, clients)
                        view.note = f"+{U.human_duration(U.EXTEND_SECONDS)}: now reverts at {_utc(record['deadline'])}"
                    action, reason = tick()
                    live.update(view)
                    SLEEP(0.1)
        else:
            while action is None:
                action, reason = tick()
                now = NOW()
                if action is None and now - last_line >= 30:
                    last_line = now
                    console.print("  " + plain_line(record, view))
                SLEEP(1.0)
    except KeyboardInterrupt:
        action = "leave"

    return conclude(record, changes, clients, action, reason)


def plain_line(record: dict, view: TryView) -> str:
    h = view.health
    parts = [f"{U.clock_left(record['deadline'] - NOW())} left"]
    if h is not None:
        for name, ro in h.rollout.items():
            parts.append(f"{name} {ro['updated']}/{ro['desired']} updated")
        parts.append(f"restarts {h.restarts}")
        for name, ms in h.metrics.items():
            for m, v in ms.items():
                was = (view.before.get(name) or {}).get(m)
                parts.append(f"{U.metric_label(m)} {U.fmt_metric(m, v)}"
                             + (f" ({U.fmt_metric(m, was)} before)" if was is not None else ""))
    return " · ".join(parts)


def extend(record: dict, seconds: int, clients: U.Clients) -> None:
    record["deadline"] = min(record["deadline"] + seconds, record["armed_at"] + U.MAX_SECONDS)
    timer = record.get("cluster_timer") or {}
    if timer.get("armed"):
        if not U.reschedule(clients, record["namespace"], timer.get("cronjobs") or [], record["deadline"]):
            timer["note"] = "the cluster timer could not be moved; it may revert at the old time"
    U.update(record["id"], deadline=record["deadline"], cluster_timer=timer)


def conclude(record: dict, changes: list[U.Change], clients: U.Clients, action: str | None, reason: str) -> str:
    console = _console()
    rid, ns = record["id"], record["namespace"]
    timer = record.get("cluster_timer") or {}
    if action == "elsewhere":
        stored = U.load(rid) or {}
        status = stored.get("status", reason)
        words = {U.KEPT: "kept", U.UNDONE: "undone", U.AUTO_UNDONE: "undone", U.EXPIRED: "reverted"}.get(status, status)
        who = stored.get("updated_by")
        where = f"by @{who}" if who and who != _me() else "from another terminal"
        console.print(f"  [accent]{escape(rid)}[/] was {words} {escape(where)}.")
        return status
    if action == "keep":
        from .cli import _require_person

        _require_person("keeping a change")
        removed = U.disarm(clients, ns, rid)
        _finish(record, U.KEPT, "kept by a person", NOW())
        console.print(_card(record, "kept", "ok", "The change stays. "
                            + ("The undo timer is removed from the cluster." if removed
                               else "Nothing will revert it.")))
        return U.KEPT
    if action == "leave":
        if timer.get("armed"):
            console.print(f"  [muted]stopped watching.[/] {escape(rid)} is still armed: it reverts at "
                          f"{_utc(record['deadline'])} unless you run [accent]sniffdog try keep {rid}[/]. "
                          f"Undo now with [accent]sniffdog try undo {rid}[/].")
            return "left"
        console.print("  [change]stopped watching, and nothing else guards this change[/] (no cluster timer), "
                      "so it is undone now.")
        action, reason = "undo", "watching stopped, and only this terminal could undo it"
    status = {"undo": U.UNDONE, "auto": U.AUTO_UNDONE, "expired": U.EXPIRED}.get(action or "", U.UNDONE)
    ok, lines = undo_all(record, changes, clients)
    record["reverted"] = ok
    _finish(record, status if ok else U.FAILED, reason if ok else "the undo did not finish: " + "; ".join(lines), NOW())
    title = {U.AUTO_UNDONE: "undone automatically", U.EXPIRED: "undone: time ran out", U.UNDONE: "undone"}[status]
    if not ok:
        console.print(_card(record, "undo failed", "bad", "Some of it could not be put back:", lines,
                            next_step=f"check with kubectl -n {ns} get deploy, then sniffdog try undo {rid} to try again"))
        return U.FAILED
    style = "bad" if status == U.AUTO_UNDONE else "change"
    lead = f"Why: {reason}." if status == U.AUTO_UNDONE else (reason[0].upper() + reason[1:] + "." if reason else "")
    console.print(_card(record, title, style, lead, lines,
                        next_step=(f"sniffdog sandbox {ns}/{changes[0].name}" if status == U.AUTO_UNDONE and changes
                                   and changes[0].kind != "created" else ""),
                        next_note=("a walled copy where you (or an agent) can re-apply the change and see why it failed, "
                                   "without touching production" if status == U.AUTO_UNDONE else "")))
    return status


def undo_all(record: dict, changes: list[U.Change], clients: U.Clients) -> tuple[bool, list[str]]:
    from . import addons

    why = addons.locked_text(record, [c.before for c in changes])
    if why:
        return False, [why]
    ns, rid = record["namespace"], record["id"]
    U.disarm(clients, ns, rid)  # first, so the cluster timer cannot race the terminal
    ok, lines = True, []
    for c in reversed(changes):
        done, line = U.undo_change(clients, ns, c)
        ok &= done
        lines.append(line)
    return ok, lines


def _card(record: dict, title: str, style: str, lead: str, lines: list[str] | None = None,
          next_step: str = "", next_note: str = "") -> Panel:
    body: list = [Text(lead, style="bold")] if lead else []
    for line in lines or []:
        body.append(Text.assemble(("  · ", "muted"), line))
    if next_step:
        body += [Text(""), Text.assemble(("next: ", "muted"), (next_step, "accent"))]
        if next_note:
            body.append(Text("      " + next_note, style="muted"))
    colour = {"ok": _accent(), "bad": "red", "change": "yellow"}.get(style, _accent())
    return Panel(Group(*body) if body else Text(""), title=f"[{style}]{escape(title)}[/] {escape(record['id'])}",
                 title_align="left", border_style=colour, padding=(0, 2))


def _pick(change_id: Optional[str], *, armed_only: bool = True) -> dict:
    console = _console()
    if change_id:
        try:
            rec = U.load(change_id)
        except ValueError as e:
            console.print(f"[red]error:[/] {escape(str(e))}")
            raise typer.Exit(2) from None
        if rec is None:
            where = "here or on the team server" if _team_on() else "on this machine"
            console.print(f"[red]error:[/] no change {escape(change_id)} {where}. "
                          "[accent]sniffdog try[/] lists them.")
            raise typer.Exit(1)
        return rec
    armed = [r for r in U.all_records(100) if r.get("status") == U.ARMED] if armed_only else []
    from .cli import _can_prompt

    if len(armed) > 1 and _can_prompt():  # more than one on a timer: say which, rather than guess
        from .connect_cli import pick

        me = _me()
        mine_first = sorted(armed, key=lambda r: (r.get("by") not in (me, None), -(r.get("created") or 0)))
        chosen = pick("Which change?", [
            (r["id"], f"{r['id']}  {_outcome_words(r):<22} "
                      + "; ".join(f"{c['name']}: {', '.join(c.get('words') or [])}" for c in r.get("changes") or [])
                      + ("" if r.get("by") in (me, None) else f"   @{r['by']}")) for r in mine_first])
        if not chosen:
            raise typer.Exit(1)
        return next(r for r in armed if r["id"] == chosen)
    rec = U.latest_armed(by=_me()) if armed_only else next(iter(U.all_records(1)), None)
    if rec is None:
        others = [r for r in U.all_records(50) if r.get("status") == U.ARMED] if armed_only else []
        if others:
            names = ", ".join(f"{r['id']} (@{r.get('by') or '?'})" for r in others[:3])
            console.print(f"None of your changes is on an undo timer. Teammates' are: {escape(names)}. "
                          "Name one to act on it, e.g. [accent]sniffdog try keep " + escape(others[0]["id"]) + "[/].")
            raise typer.Exit(1)
        console.print("Nothing is on an undo timer right now. [accent]sniffdog try[/] lists recent ones.")
        raise typer.Exit(1)
    return rec


def _complete_change(incomplete: str) -> list[tuple[str, str]]:
    """Tab completion: changes still on an undo timer, with what each one changed."""
    try:
        records = [r for r in U.all_records(60) if r.get("status") == U.ARMED]
    except Exception:  # noqa: BLE001 - completion must never print an error
        return []
    return [(r["id"], "; ".join(f"{c['name']}: {', '.join(c.get('words') or [])}" for c in r.get("changes") or []))
            for r in records if r["id"].startswith(incomplete)]


def keep(change_id: Optional[str] = typer.Argument(None, help="the change id (left out: yours, or pick one)",
                                                    autocompletion=_complete_change)):
    """Keep a change that is on an undo timer. Needs a person at a terminal."""
    from .cli import _require_person

    _require_person("keeping a change")
    console = _console()
    rec = _pick(change_id)
    if rec.get("status") != U.ARMED:
        console.print(f"{escape(rec['id'])} is not on a timer any more: it was {escape(_outcome_words(rec))}.")
        raise typer.Exit(1)
    if NOW() > rec["deadline"] + 60 and (rec.get("cluster_timer") or {}).get("armed"):
        console.print(f"[change]too late:[/] {escape(rec['id'])}'s timer has already fired. "
                      "[accent]sniffdog try[/] shows what it did.")
        raise typer.Exit(1)
    clients = _connect(rec.get("context") or None)
    removed = U.disarm(clients, rec["namespace"], rec["id"])
    _finish(rec, U.KEPT, "kept by a person", NOW())
    _telemetry(U.KEPT, bool(removed), bool(rec.get("detached")))
    what = ", ".join(U.Change.from_dict(c).ref for c in rec.get("changes") or [])
    console.print(f"  [ok]✓ kept[/] {escape(rec['id'])}: {escape(what)} stays as it is."
                  + (" The undo timer is removed from the cluster." if removed else ""))


def undo_cmd(change_id: Optional[str] = typer.Argument(None, help="the change id (left out: yours, or pick one)",
                                                    autocompletion=_complete_change),
             force: bool = typer.Option(False, "--force", help="undo even though the Deployment changed again since")):
    """Undo a change now. Works from anywhere, scripts and agents included: putting things back is always allowed."""
    console = _console()
    rec = _pick(change_id)
    if rec.get("status") in (U.UNDONE, U.AUTO_UNDONE) or (rec.get("status") == U.EXPIRED and rec.get("reverted")):
        console.print(f"{escape(rec['id'])} is already undone ({escape(_outcome_words(rec))}).")
        return
    if rec.get("status") == U.NO_CHANGE:
        console.print(f"{escape(rec['id'])} changed nothing, so there is nothing to undo.")
        return
    clients = _connect(rec.get("context") or None)
    changes = [U.Change.from_dict(c) for c in rec.get("changes") or []]
    moved = []
    for c in changes:
        if c.resource != "deployment":
            cur = U.read_other(clients, rec["namespace"], c.resource, c.name)
            if cur is not None and c.after_print and U.fingerprint(c.resource, cur) != c.after_print \
                    and not U.is_reverted(cur, c):
                moved.append(c.ref)
            continue
        cur = U.read_deployment(clients, rec["namespace"], c.name)
        gen = (rec.get("after_generation") or {}).get(c.name)
        if cur is not None and gen is not None and (cur.get("metadata") or {}).get("generation") != gen \
                and not U.is_reverted(cur, c):
            moved.append(c.ref)
    if moved and not force:
        console.print(f"[change]careful:[/] {escape(', '.join(moved))} changed again after {escape(rec['id'])}. "
                      "Undoing would also throw those later changes away. Add --force if that is what you want.")
        raise typer.Exit(1)
    ok, lines = undo_all(rec, changes, clients)
    _finish(rec, U.UNDONE if ok else U.FAILED, "undone with sniffdog try undo" if ok else "; ".join(lines), NOW())
    _telemetry(U.UNDONE if ok else U.FAILED, bool((rec.get("cluster_timer") or {}).get("armed")),
               bool(rec.get("detached")))
    console.print(_card(rec, "undone" if ok else "undo failed", "change" if ok else "bad", "", lines))
    if not ok:
        raise typer.Exit(1)


def _outcome_words(rec: dict) -> str:
    st = rec.get("status")
    if st == U.ARMED:
        left = rec["deadline"] - NOW()
        return f"armed, {U.clock_left(left)} left" if left > 0 else "armed, past its deadline"
    if st == U.EXPIRED:
        return "reverted at the deadline" if rec.get("reverted", True) else "not undone (nothing was watching)"
    return {U.KEPT: "kept", U.UNDONE: "undone", U.AUTO_UNDONE: "undone automatically", U.FAILED: "failed",
            U.NO_CHANGE: "nothing changed"}.get(st, st or "?")


def reconcile(rec: dict, clients_for: Callable[[dict], U.Clients | None]) -> dict:
    """An armed change past its deadline: learn from the cluster whether the timer reverted it, and tidy up."""
    if rec.get("status") != U.ARMED or NOW() < rec["deadline"] + 90:
        return rec
    clients = clients_for(rec)
    if clients is None:
        return rec
    changes = [U.Change.from_dict(c) for c in rec.get("changes") or []]
    try:
        reverted = all(U.is_reverted(U.read_deployment(clients, rec["namespace"], c.name) if c.resource == "deployment"
                                     else U.read_other(clients, rec["namespace"], c.resource, c.name), c)
                       for c in changes if U.timer_covers(c))
    except Exception:  # noqa: BLE001 - cannot tell now; try again next time
        return rec
    fired = U.timer_fired(clients, rec["namespace"], rec["id"]) if rec.get("cluster_timer", {}).get("armed") else None
    U.disarm(clients, rec["namespace"], rec["id"])
    if reverted:
        why = "reverted by the cluster timer" if fired else "back as it was at the deadline"
    elif fired == "failed":
        why = "the cluster timer ran but could not revert it"
    else:
        why = "nobody kept or undid it, and nothing was watching when time ran out"
    rec.update(reverted=reverted)
    return _finish(rec, U.EXPIRED, why, NOW())


def changes_cmd(as_json: bool = typer.Option(False, "--json"),
                limit: int = typer.Option(20, "--limit", help="how many to show")):
    """Recent changes made with `sniffdog try`, and what became of each."""
    console = _console()
    cache: dict[str, U.Clients | None] = {}

    def clients_for(rec: dict) -> U.Clients | None:
        key = rec.get("context") or ""
        if key not in cache:
            try:
                cache[key] = CLIENTS(key or None)
            except Exception:  # noqa: BLE001 - no cluster now: show what is known
                cache[key] = None
        return cache[key]

    records = [reconcile(r, clients_for) for r in U.all_records(limit)]
    if as_json:
        slim = [{k: v for k, v in r.items() if k not in ("changes",)}
                | {"changed": [{"name": c["name"], "kind": c["kind"], "words": c["words"]} for c in r.get("changes") or []]}
                for r in records]
        typer.echo(json.dumps(slim, indent=2, default=str))
        return
    if not records:
        console.print("No changes yet. Try one: [accent]sniffdog try -- kubectl -n <ns> set env deploy/<name> "
                      "KEY=value[/]")
        return
    t = Table(box=None, header_style="muted", pad_edge=False, padding=(0, 2))
    me = _me()
    team = any((r.get("by") or me) != me for r in records)  # a "who" column only when someone else is in it
    for col in ("id", "when", *(("who",) if team else ()), "what changed", "outcome", "command"):
        t.add_column(col, no_wrap=col != "what changed" and col != "command", overflow="fold")
    for r in records:
        what = "; ".join(f"{c['name']}: {', '.join(c['words'])}" for c in r.get("changes") or []) or "-"
        st = r.get("status")
        style = {U.ARMED: "accent", U.KEPT: "ok", U.AUTO_UNDONE: "bad", U.FAILED: "bad"}.get(st, "")
        if st == U.EXPIRED and r.get("reverted") is False:
            style = "bad"
        when = time.strftime("%b %d %H:%M", time.localtime(r.get("created") or 0))
        cmd = r.get("command") or ""
        who = (("you" if (r.get("by") or me) == me else "@" + r["by"]),) if team else ()
        outcome = _outcome_words(r)
        if st not in (U.ARMED, None) and r.get("updated_by") and r["updated_by"] != me and st != U.EXPIRED:
            outcome += f" by @{r['updated_by']}"
        t.add_row(r["id"], when, *who, escape(what), Text(outcome, style=style),
                  Text(cmd if len(cmd) <= 60 else cmd[:59] + "…", style="muted"))
    console.print(t)
    stranded = [r for r in records if r.get("status") == U.EXPIRED and r.get("reverted") is False]
    for r in stranded:
        console.print(f"  [bad]{escape(r['id'])} is still changed[/]: {escape(r.get('reason') or '')}. "
                      f"Undo it with [accent]sniffdog try undo {r['id']}[/], or keep it with "
                      f"[accent]sniffdog try keep {r['id']}[/].")
    armed = [r for r in records if r.get("status") == U.ARMED]
    if armed:
        console.print(f"  [muted]{len(armed)} on a timer: sniffdog try keep <id> keeps one, sniffdog try undo <id> undoes it.[/]")


def register(app: typer.Typer) -> None:
    panel = "Changes"
    app.command("try", rich_help_panel=panel, context_settings={"ignore_unknown_options": True,
                                                                "allow_interspersed_args": False})(try_cmd)
