"""The terminal experience of ``sniffdog chat``: what you see while the agent works.

Kept apart from the agent loop so it can be tested with a recording console. Everything here is
presentation; nothing decides what runs.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Callable

from rich.console import Console, Group
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

# What approving a canary does to the cluster, said before the person approves it.
HOW_IT_RUNS = ("A workload that can be copied is tested on copies that take live traffic next to it, and the "
               "deployment itself is not changed until the fix is proven. One that cannot be copied is changed "
               "directly and rolled back if the prediction fails.")

ACCENT = "#10b981"  # the emerald of the product site

THEME = Theme({
    "accent": f"bold {ACCENT}",
    "muted": "dim",
    "read": "cyan",
    "change": "bold yellow",
    "ok": f"bold {ACCENT}",
    "bad": "bold red",
})

SLASH_COMMANDS = {
    "/help": "show this list",
    "/doctor": "check the model, the cluster, your permissions and the metrics again",
    "/memory": "what the agent remembers about your systems",
    "/remember": "/remember <note>: keep a fact for future sessions",
    "/forget": "/forget <id>: drop a note",
    "/fixes": "the fix tracker (what is proposed, running, confirmed)",
    "/fix": "/fix <id>: one fix, its proof and conversation",
    "/scorecard": "how each connected AI agent's fixes did against an unchanged copy",
    "/verdict": "/verdict <submission id>: one agent fix's verdict card",
    "/clear": "clear the screen",
    "/exit": "leave (same as ctrl-d); the session is saved",
}

# the one tool that changes the cluster; everything else reads, plans or takes notes
CHANGES = {"run_canary"}
# shown the moment they start, because they run long or stop for a person
SHOWN_AT_ONCE = CHANGES | {"task"}


def call_line(name: str, args: dict) -> str:
    """A tool call as the command an SRE would have typed, so the transcript reads like their own shell."""
    a = {k: v for k, v in (args or {}).items() if v not in (None, "")}
    ns = a.get("namespace") or "default"
    if name == "k8s_get":
        line = f"kubectl get {a.get('kind', '?')} -n {ns}"
    elif name == "k8s_describe":
        line = f"kubectl describe {a.get('kind', '?')} {a.get('name', '?')} -n {ns}"
    elif name == "k8s_logs":
        line = (f"kubectl logs {a.get('pod', '?')} -n {ns}" + (" --previous" if a.get("previous") else "")
                + (f" --tail {a['tail']}" if "tail" in a else ""))
    elif name == "k8s_events":
        line = f"kubectl get events -n {ns}" + (f" ({a['name']})" if a.get("name") else "")
    elif name == "promql_query":
        line = f"promql {a.get('query', '')}"
    elif name == "list_incidents":
        line = "incidents"
    elif name == "list_fixes":
        line = " ".join(["fixes", *(f"{k}={v}" for k, v in a.items())])
    elif name == "show_fix":
        line = f"fix {a.get('contract_id', '?')}"
    elif name == "plan_fixes":
        line = f"plan fixes for {a.get('incident_id', '?')}"
    elif name == "dry_run_fix":
        line = f"dry-run {a.get('contract_id', '?')}"
    elif name == "run_canary":
        line = f"run canary {a.get('contract_id', '?')}"
    elif name == "report_incident":
        line = f"record incident {ns}/{a.get('deployment', '?')} ({a.get('failure_type', '?')})"
    elif name == "comment_on_fix":
        line = f"comment on {a.get('contract_id', '?')}"
    elif name == "referee_scorecard":
        line = "scorecard"
    elif name == "what_died":
        line = f"sniffdog brief --since {a.get('hours', 24):g}h" + (f" -n {a['namespace']}" if a.get("namespace") else "")
    elif name == "what_changed":
        line = f"sniffdog brief --timeline --since {a.get('hours', 12):g}h" + (f" -n {a['namespace']}" if a.get("namespace") else "")
    elif name == "remember":
        line = "remember " + re.sub(r"\s+", " ", str(a.get("note", "")))
    elif name == "recall":
        line = f"recall {a.get('query', '')}"
    elif name == "task":
        line = "investigate " + re.sub(r"\s+", " ", str(a.get("description", "")))
    else:
        line = " ".join([name.replace("_", " "), *(f"{k}={v}" for k, v in a.items() if k not in ("body", "description"))])
    line = line.strip()
    return line if len(line) <= 110 else line[:109] + "…"


def problem_of(text: str) -> str | None:
    """The human part of a tool's error (None when the result is not an error)."""
    if not text.startswith("ERROR:"):
        return None
    body = text[len("ERROR:"):].strip()
    for marker in (" This will keep failing", " Do not retry"):
        cut = body.find(marker)
        if cut != -1:
            body = body[:cut]
    return re.sub(r"\s+", " ", body).strip()


def make_console(**kw) -> Console:
    return Console(theme=THEME, highlight=False, **kw)


def summarize_result(name: str, text: str, width: int = 100) -> str:
    """One quiet line about what a tool returned, so the transcript shows evidence without a wall of text."""
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    if not lines:
        return "no output"
    if lines[0] == "FINDINGS:":  # cluster reads lead with findings: show the first, count the rest
        found = [ln[2:] for ln in lines[1:] if ln.startswith("- ")]
        if found:
            more = f" (+{len(found) - 1} more findings)" if len(found) > 1 else ""
            return (found[0] if len(found[0]) <= width else found[0][: width - 1] + "…") + more
    first = re.sub(r"\s+", " ", lines[0]).strip()
    extra = f" (+{len(lines) - 1} more lines)" if len(lines) > 1 else ""
    if len(first) > width:
        first = first[: width - 1] + "…"
    return first + extra


def parse_description(description: str) -> tuple[str, list[tuple[str, str]]]:
    """Split the approval text (`headline` then `  label: value` lines) into a title and rows."""
    lines = description.strip().splitlines()
    if not lines:
        return "", []
    headline, rows, trailing = lines[0], [], []
    for ln in lines[1:]:
        m = re.match(r"^\s+([A-Za-z][A-Za-z ]{1,16}):\s+(.*)$", ln)
        if m:
            rows.append((m.group(1).strip(), m.group(2).strip()))
        elif ln.strip():
            trailing.append(ln.strip())
    if trailing:
        rows.append(("note", " ".join(trailing)))
    return headline, rows


class ChatUI:
    def __init__(self, console: Console, *, thread: str, handle: str, mode: str, model: str = "",
                 meter=None, checks=None) -> None:
        self.console, self.thread, self.handle, self.mode, self.model = console, thread, handle, mode, model
        self._status = None
        self.tool_count = 0
        self.meter = meter
        self.checks = list(checks or [])  # what this session is connected to (doctor.Check)
        self._turn_start = (0.0, 0)
        self._pending: dict[str, str] = {}  # call id -> its line, printed when the result arrives
        self._last_problem: str | None = None
        self._writing = ""  # the answer so far, shown under the spinner until the whole message arrives

    def turn_started(self) -> None:
        self._pending.clear()
        self._last_problem = None
        self._writing = ""
        if self.meter is not None:
            self._turn_start = (self.meter.usd, self.meter.tokens)

    def turn_finished(self) -> None:
        """One quiet line: what this answer cost, and the session so far."""
        if self.meter is None or self.meter.tokens == self._turn_start[1]:
            return
        usd, toks = self.meter.usd - self._turn_start[0], self.meter.tokens - self._turn_start[1]
        size = f"{toks / 1000:.1f}k tokens" if toks >= 1000 else f"{toks} tokens"
        this = f"{size} · ${usd:.4f}" if usd or not self.meter.unpriced else f"{size} · cost unknown"
        session = f"   session {self.meter.summary()}" if self.meter.calls and self._turn_start[1] else ""
        self.console.print(f"  [muted]↳ {this}{session}[/]")

    # ── framing ──────────────────────────────────────────────────────────

    def banner(self) -> None:
        title = Text.assemble(("sniffdog", "accent"), ("  fixes that prove they work", "muted"))
        meta = Text.assemble(
            (f"@{self.handle}", "bold"), (f" ({self.mode})", "muted"),
            ("  ·  ", "muted"), (self.model or "model: default", "muted"),
            ("  ·  ", "muted"), (f"session {self.thread}", "muted"))
        hint = Text.assemble(
            ("Ask about a symptom or paste an alert, for example: ", "muted"),
            "why is checkout restarting in shop?",
            ("\nRead-only investigation runs freely; changes always ask first.  /help for commands · ctrl-d exits",
             "muted"))
        connected = []
        if self.checks:
            from .doctor import checks_table

            connected = [Text(""), checks_table(self.checks)]
        body = [title, meta, *connected, Text(""), hint]
        self.console.print(Panel(Group(*body), border_style=ACCENT, padding=(0, 1)))

    def cluster_name(self) -> str:
        """The cluster this session talks to, for the line that is always on screen."""
        check = next((c for c in self.checks if c.name == "cluster"), None)
        if check is None:
            return ""
        return check.detail.split(" · ")[0] if check.ok else ("no cluster" if check.ok is False else "")

    def toolbar(self) -> str:
        cost = f" · {self.meter.summary()}" if self.meter is not None and self.meter.calls else ""
        where = f" · {self.cluster_name()}" if self.cluster_name() else ""
        return (f" sniffdog{where} · @{self.handle} ({self.mode}) · {self.tool_count} tool calls{cost} · "
                "/help  ctrl-d to exit ")

    def help(self) -> None:
        t = Table(box=None, show_header=False, pad_edge=False)
        for cmd, text in SLASH_COMMANDS.items():
            t.add_row(f"[accent]{escape(cmd)}[/]", text)
        self.console.print(t)

    # ── a turn in progress ───────────────────────────────────────────────

    def activity(self) -> str:
        """What the spinner says: the read in flight (and how many more), writing, or just thinking."""
        if self._pending:
            first, *rest = self._pending.values()
            return first + (f" (+{len(rest)} more)" if rest else "")
        return "writing" if self._writing.strip() else "thinking"

    def preview(self, rows: int = 8) -> list[str]:
        """The last few lines of the answer being written, wrapped to the terminal."""
        import textwrap

        width = max(20, self.console.width - 6)
        lines: list[str] = []
        for paragraph in self._writing.strip().splitlines():
            lines += textwrap.wrap(paragraph, width) or [""]
        return lines[-rows:]

    def _spinner_text(self) -> Text:
        text = Text(f"{self.activity()}…", style="muted")
        for line in self.preview() if not self._pending else []:
            text.append("\n  " + line, style="not dim")
        return text

    def _relabel(self) -> None:
        if self._status is not None:
            self._status.update(self._spinner_text())

    def token(self, words: str) -> None:
        """A piece of the answer as the model writes it: shown live, replaced by the rendered message at the end."""
        self._writing += words
        self._relabel()

    @contextmanager
    def thinking(self, label: str = "thinking"):
        self._status = self.console.status(f"[muted]{label}…[/]", spinner="dots", spinner_style=ACCENT)
        self._status.start()
        try:
            yield self
        finally:
            self._status.stop()
            self._status = None

    def _quiet(self, fn: Callable[[], None]) -> None:
        """Print without fighting the spinner for the terminal line."""
        if self._status is not None:
            self._status.stop()
        try:
            fn()
        finally:
            if self._status is not None:
                self._status.start()

    def message(self, text: str) -> None:
        self._writing = ""  # the preview gives way to the finished, rendered message
        self._relabel()
        self._quiet(lambda: (self.console.print(), self.console.print(Markdown(text.strip())),
                             self.console.print()))

    def _call(self, name: str, line: str) -> None:
        style, mark = ("change", "▲") if name in CHANGES else ("read", "›")
        self.console.print(f"  [{style}]{mark} {escape(line)}[/]")

    def tool(self, name: str, args: dict, call_id: str | None = None) -> None:
        """A read is held until its result arrives, so each call is printed with what it found even when several
        run at once; a change, or anything long, is shown the moment it starts."""
        self.tool_count += 1
        line = call_line(name, args)
        if call_id is None or name in SHOWN_AT_ONCE:
            self._quiet(lambda: self._call(name, line))
            return
        self._pending[call_id] = line
        self._relabel()

    def result(self, name: str, text: str, call_id: str | None = None) -> None:
        line = self._pending.pop(call_id, None) if call_id is not None else None
        if name in ("write_todos",):
            self._relabel()
            return

        def show():
            if line is not None:
                self._call(name, line)
            problem = problem_of(text)
            if problem is None:
                self.console.print(f"    [muted]└ {escape(summarize_result(name, text))}[/]")
            elif problem == self._last_problem:
                self.console.print("    [muted]└[/] [bad]✗[/] [muted]same problem[/]")
            else:
                self._last_problem = problem
                self.console.print(f"    [muted]└[/] [bad]✗[/] {escape(problem)}")

        self._quiet(show)
        self._relabel()

    def canary_event(self, event: dict) -> None:
        """One line per canary phase as it happens (called from the harness thread while the turn waits)."""
        import time

        kind = event.get("type", "")
        if kind not in _PHASES:
            return
        now = time.monotonic()
        if getattr(self, "_canary_t0", None) is None or now - self._canary_last > 600:
            self._canary_t0 = now
        self._canary_last = now
        label, style = _PHASES[kind]
        content = str(event.get("content", ""))
        if kind == "canary_verdict" and content.lower().startswith(("refuted", "harm")):
            style = "bad"
        mark = "✗" if style == "bad" else "✓"
        self._quiet(lambda: self.console.print(
            f"    [{style}]{mark}[/] [muted]{now - self._canary_t0:4.0f}s[/]  [{style}]{escape(label)}[/]"
            f"  [muted]{escape(content[:100])}[/]"))

    # ── approvals ────────────────────────────────────────────────────────

    def approval_card(self, req: dict) -> Panel:
        headline, rows = parse_description(req.get("description") or req["name"])
        table = Table(box=None, show_header=False, pad_edge=False, expand=True)
        table.add_column(style="muted", no_wrap=True, width=12)
        table.add_column(overflow="fold")
        for label, value in rows:
            style = "bad" if label == "aborts if" and value != "none" else ""
            table.add_row(label, Text(value, style=style))
        body = Group(Text(headline, style="bold"), Text(""), table) if rows else Text(headline)
        return Panel(body, title="[change]approval needed[/]", title_align="left", border_style="yellow",
                     padding=(1, 2))

    async def approve(self, req: dict, ask: Callable[[str], "object"]) -> dict:
        """`ask(prompt)` returns the typed answer (an awaitable): y / n / a reason to reject."""
        def show():
            self.console.print(self.approval_card(req))
        self._quiet(show)
        if self._status is not None:
            self._status.stop()
        answer = (await ask("approve?  [y]es · [n]o · or type a reason to reject › ")).strip()
        if answer.lower() in ("y", "yes"):
            self.console.print("[ok]approved[/]: running the canary; it rolls back by itself if the prediction fails\n")
            if self._status is not None:
                self._status.start()
            return {"type": "approve"}
        reason = answer if answer.lower() not in ("", "n", "no") else "not approved"
        self.console.print(f"[bad]rejected[/]: {escape(reason)}\n")
        if self._status is not None:
            self._status.start()
        return {"type": "reject", "message": reason}

    def interrupted(self) -> None:
        self.console.print("[muted]interrupted. The session is saved; ask again or continue.[/]")

    def switched(self, from_spec: str, to_spec: str, reason: str) -> None:
        """The provider failed over: say so once, and name the model now answering."""
        self.model = to_spec
        self._quiet(lambda: self.console.print(
            f"  [change]⚠[/] [muted]{escape(from_spec)} is unavailable ({escape(reason)}); "
            f"continuing on[/] [bold]{escape(to_spec)}[/]"))


# ── the canary, live ─────────────────────────────────────────────────────────

# harness event type -> (label, style of the mark)
_PHASES = {
    "verification": ("checked", "muted"),
    "dry_run": ("dry-run accepted", "muted"),
    "approved": ("approved", "ok"),
    "canary_started": ("canary arms created", "ok"),
    "canary_ready": ("arms serving traffic", "ok"),
    "canary_verdict": ("judged", "ok"),
    "promote": ("promoted to the workload", "ok"),
    "apply": ("applied", "ok"),
    "canary_cleanup": ("clean-up", "muted"),
    "rollback": ("rolled back", "change"),
    "held": ("held", "change"),
    "verdict": ("verdict", "ok"),
}

_WAITING = {
    None: "starting",
    "approved": "creating canary arms",
    "canary_started": "waiting for both arms to serve traffic",
    "canary_ready": "judging treatment against control (sequential test)",
    "canary_verdict": "applying the verified change",
    "promote": "verifying the live workload",
    "apply": "verifying the live workload",
}


class CanaryView:
    """A timeline that fills in as the harness reports progress; a spinner row shows what it is waiting on."""

    def __init__(self, console: Console, title: str = "") -> None:
        self.console, self.title = console, title
        self.rows: list[tuple[float, str, str, str]] = []  # (seconds, label, detail, style)
        self.last: str | None = None
        self.t0 = 0.0
        self.finished = False
        self._live = None

    def feed(self, event: dict) -> None:
        import time

        kind = event.get("type", "")
        if kind not in _PHASES:
            return
        label, style = _PHASES[kind]
        content = str(event.get("content", ""))
        if kind == "canary_verdict" and content.lower().startswith(("refuted", "harm")):
            style = "bad"
        if kind == "rollback" and (event.get("metadata") or {}).get("ok") is False:
            style = "bad"
        self.rows.append((time.monotonic() - self.t0, label, content[:140], style))
        self.last = kind
        if self._live is not None:
            self._live.update(self)

    def __rich__(self):
        t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 1))
        t.add_column(width=2)
        t.add_column(style="muted", width=6, justify="right")
        t.add_column(no_wrap=True)
        t.add_column(style="muted", overflow="ellipsis", no_wrap=True)
        for secs, label, detail, style in self.rows:
            t.add_row(Text("✓" if style != "bad" else "✗", style=style), f"{secs:4.0f}s", Text(label, style=style),
                      detail)
        if not self.finished:
            from rich.spinner import Spinner

            t.add_row(Spinner("dots", style=ACCENT), "", Text(_WAITING.get(self.last, "working"), style="muted"), "")
        return Panel(t, title=f"[accent]canary[/] {escape(self.title)}", title_align="left", border_style=ACCENT,
                     padding=(0, 1))

    @contextmanager
    def live(self):
        import time

        from rich.live import Live

        self.t0 = time.monotonic()
        with Live(self, console=self.console, refresh_per_second=8, transient=False) as live:
            self._live = live
            try:
                yield self
            finally:
                self.finished = True
                live.update(self)
                self._live = None
        self.console.print()  # a gap before whatever prints next


def proof_bar(lower: float, upper: float, effect: float, *, span: float = 1.0, width: int = 41) -> Text:
    """The causal 95% confidence sequence on a -span..+span axis. The filled run is the interval, the dot is the
    estimate, and the bar marks zero: an interval entirely right of zero is a proven benefit, one that straddles
    zero is not proven yet."""
    def pos(x: float) -> int:
        return max(0, min(width - 1, round((x + span) / (2 * span) * (width - 1))))

    lo, hi, zero, dot = pos(lower), pos(upper), pos(0.0), pos(effect)
    text = Text()
    for i in range(width):
        if i == dot:
            ch, style = "●", "bold"
        elif lo <= i <= hi:
            ch = "█"
            style = ACCENT if lower > 0 else ("red" if upper < 0 else "yellow")
        elif i == zero:
            ch, style = "│", "muted"
        else:
            ch, style = "─", "muted"
        text.append(ch, style=style)
    return text


def outcome_card(console: Console, contract_id: str, result: dict, status_markup: str) -> None:
    """The last thing a review prints: what happened and why, in a box."""
    outcome = str(result.get("outcome") or result.get("status") or "?")
    colour = ACCENT if outcome == "confirmed" else ("red" if outcome in ("refuted", "aborted", "failed",
                                                                          "rolled_back") else "yellow")
    body = [Text.from_markup(f"{status_markup}  [muted]evidence:[/] {escape(str(result.get('evidence') or '-'))}")]
    if result.get("detail"):
        body += [Text(""), Text(str(result["detail"]))]
    console.print(Panel(Group(*body), title=f"[bold]{escape(contract_id)}[/]", title_align="left",
                        border_style=colour, padding=(0, 2)))


# ── the referee: a verdict reads as one card that leads with the answer ──────────────

_WORD_STYLE = {"proven": "ok", "not proven": "change", "made things worse": "bad", "couldn't tell": "change",
               "blocked": "change", "rejected": "muted", "waiting for approval": "accent", "testing": "accent"}


def verdict_card(view: dict) -> Panel:
    sid, words = view.get("submission_id", ""), view.get("words", "")
    style = _WORD_STYLE.get(words, "")
    rows = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
    rows.add_column(style="muted", no_wrap=True)
    rows.add_column(overflow="fold")
    rows.add_row("agent", escape(view.get("agent", "")))
    if view.get("metric"):
        rows.add_row("judged on", escape(view["metric"].replace("_", " ")) + (
            f"  ({view['evidence']} evidence)" if view.get("evidence") else ""))
    ci = view.get("ci_pct")
    if ci and view.get("effect_pct") is not None:
        span = max(1.0, max(abs(ci[0]), abs(ci[1])) / 100 * 1.2)
        rows.add_row("effect", Text.assemble(proof_bar(ci[0] / 100, ci[1] / 100, view["effect_pct"] / 100, span=span),
                                             f"  {view['effect_pct']:+g}%  (95% CI {ci[0]:g}% to {ci[1]:g}%)"))
    guards = view.get("guardrails") or {}
    if guards.get("checked") or guards.get("unchecked"):
        g = ", ".join(m.replace("_", " ") for m in guards.get("checked") or []) or "none"
        missing = guards.get("unchecked") or []
        rows.add_row("do-no-harm", escape(g) + (f"  [muted](no data for {escape(', '.join(missing))})[/]" if missing else ""))
    rows.add_row("deployment", "[change]changed[/]" if view.get("production_touched") else "not changed")
    if view.get("promotion"):
        rows.add_row("promotion", escape(view["promotion"].replace("_", " ")))
    if words == "waiting for approval":
        rows.add_row("approve", f"[accent]sniffdog referee approve {escape(sid)}[/]  [muted]tests it on a copy[/]")
        rows.add_row("reject", f"[accent]sniffdog referee reject {escape(sid)} --reason \"...\"[/]")
    elif words == "proven" and not view.get("promotion"):
        rows.add_row("promote", f"[accent]sniffdog referee promote {escape(sid)}[/]  [muted]ships it[/]")
        rows.add_row("decline", f"[accent]sniffdog referee reject {escape(sid)} --reason \"...\"[/]")
    body = Group(Text(view.get("sentence", ""), style=f"bold {style}".strip()), Text(""), rows)
    return Panel(body, title=f"[accent]verdict[/] {escape(sid)}", title_align="left", border_style=style or ACCENT,
                 padding=(1, 2))


def scorecard_table(cards: dict) -> Table:
    t = Table(box=None, show_header=True, header_style="muted", pad_edge=False, padding=(0, 1))
    t.add_column("agent", no_wrap=True, min_width=10)
    for col in ("proven", "not proven", "worse", "unclear", "blocked", "score", "effect"):
        t.add_column(col, justify="right", no_wrap=True)
    for agent, c in sorted(cards.items(), key=lambda kv: -kv[1].get("wilson_lower_bound", 0)):
        eff = c.get("median_effect_pct")
        t.add_row(escape(agent), f"[ok]{c['proven']}[/]", str(c["not_proven"]),
                  f"[bad]{c['made_worse']}[/]" if c["made_worse"] else "0", str(c["couldnt_tell"]), str(c["blocked"]),
                  f"{c['wilson_lower_bound']:.2f}" if c["trials"] else "-", f"{eff:+g}%" if eff is not None else "-")
    return t
