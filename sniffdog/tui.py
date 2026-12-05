"""The home screen: `sniffdog` with no arguments, on a terminal.

Everything an on-call person looks at, on one screen, kept fresh; and the next thing to do one key away instead
of a command to remember:

    1 Now       what died and why (the brief), what is heading for trouble, changes on an undo timer
                enter runs the brief's suggested next step (after showing it); k / u keep or undo a change
    2 Changes   every `sniffdog try` change, the team's too: k keep · u undo
    3 Fixes     the fix tracker: enter opens one · a approve (the test runs) · x reject with a reason
    4 Inbox     shares, mentions, assignments, verdicts: enter opens the fix · m marks all read
    5 Timeline  what happened, in order, by whom
    6 Team      who you are, who is on the team: i invite · x remove · j join · l leave

    anywhere:   c chat with the agent · t try a change · a ask one question · d doctor · r refresh
                ctrl+p every action, searchable · q quit

Long or interactive work (the chat, a canary, `try`, `tune`) runs in the plain terminal exactly as the commands
do, and the screen comes back when it is done. `sniffdog chat` still opens the chat directly;
SNIFFDOG_HOME_SCREEN=off (or a pipe) keeps a bare `sniffdog` opening the chat.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from io import StringIO
from typing import Any, Callable

from rich.console import Console
from rich.markup import escape
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.command import DiscoveryHit, Hit, Hits, Provider
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import Button, DataTable, Footer, Input, Label, Static, TabbedContent, TabPane

from rich.theme import Theme as RichTheme

from .ui import ACCENT, THEME

VIVID = RichTheme({**THEME.styles, "muted": "#8b9bb4", "read": "#22d3ee", "change": "bold #fbbf24",
                   "ok": "bold #34d399", "bad": "bold #f87171", "accent": "bold #34d399", "dim": "#8b9bb4"})
GREEN, CYAN, AMBER, RED, VIOLET, GREY = "#34d399", "#22d3ee", "#fbbf24", "#f87171", "#a78bfa", "#8b9bb4"

BRIEF_WINDOW = 24 * 3600
TABS = ("now", "changes", "fixes", "inbox", "timeline", "team")


# ── small helpers ────────────────────────────────────────────────────────────

def rich_text(draw: Callable[[Console], None], width: int = 96) -> Text:
    """Whatever one of the CLI's renderers prints, as text this screen can show: the same words and colours."""
    buf = StringIO()
    con = Console(file=buf, theme=VIVID, width=width, force_terminal=True, color_system="truecolor",
                  highlight=False, legacy_windows=False)
    draw(con)
    return Text.from_ansi(buf.getvalue().rstrip("\n"))


def ago(t: float | None, now: float | None = None) -> str:
    if not t:
        return ""
    s = (now or time.time()) - t
    if s < 0:
        return "soon"
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{s / 60:.0f}m ago"
    if s < 86400 * 2:
        return f"{s / 3600:.0f}h ago"
    return f"{s / 86400:.0f}d ago"


def cli_args(command: str) -> list[str]:
    """A suggested command (`sniffdog tune shop/api --memory 512Mi`) as the arguments to run it with."""
    parts = shlex.split(command)
    return parts[1:] if parts and parts[0] == "sniffdog" else parts


# ── dialogs ──────────────────────────────────────────────────────────────────

class Confirm(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "no", "cancel"), Binding("y", "yes", "yes", show=False)]

    def __init__(self, title: str, body: str | Text = "", yes: str = "Go ahead") -> None:
        super().__init__()
        self._title, self._body, self._yes = title, body, yes

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._title, classes="dialog-title")
            if self._body:
                yield Static(self._body, classes="dialog-body")
            with Horizontal(classes="dialog-buttons"):
                yield Button(self._yes, variant="primary", id="yes")
                yield Button("Cancel", id="no")

    def on_mount(self) -> None:
        self.query_one("#yes", Button).focus()

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class Ask(ModalScreen[dict | None]):
    """One or more text fields; dismisses with their values, or None when cancelled."""
    BINDINGS = [Binding("escape", "cancel", "cancel")]

    def __init__(self, title: str, fields: list[tuple[str, str, str]], note: str = "", ok: str = "OK") -> None:
        super().__init__()
        self._title, self._fields, self._note, self._ok = title, fields, note, ok  # (key, label, placeholder)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._title, classes="dialog-title")
            if self._note:
                yield Static(self._note, classes="dialog-body muted")
            for key, label, placeholder in self._fields:
                yield Label(label, classes="field-label")
                yield Input(placeholder=placeholder, id=f"f-{key}")
            with Horizontal(classes="dialog-buttons"):
                yield Button(self._ok, variant="primary", id="ok")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        self.query(Input).first().focus()

    def _values(self) -> dict:
        return {key: self.query_one(f"#f-{key}", Input).value.strip() for key, _, _ in self._fields}

    @on(Input.Submitted)
    def submitted(self, event: Input.Submitted) -> None:
        inputs = list(self.query(Input))
        i = inputs.index(event.input)
        if i + 1 < len(inputs):
            inputs[i + 1].focus()
        else:
            self.dismiss(self._values())

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self._values() if event.button.id == "ok" else None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class Show(ModalScreen[None]):
    """A result to read (an invite to pass on), with a copy button."""
    BINDINGS = [Binding("escape", "close", "close"), Binding("c", "copy", "copy")]

    def __init__(self, title: str, body: str | Text, copy: str = "") -> None:
        super().__init__()
        self._title, self._body, self._copy = title, body, copy

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide"):
            yield Label(self._title, classes="dialog-title")
            yield Static(self._body, classes="dialog-body")
            with Horizontal(classes="dialog-buttons"):
                if self._copy:
                    yield Button("Copy", variant="primary", id="copy")
                yield Button("Close", id="close")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "copy":
            self.action_copy()
        else:
            self.dismiss(None)

    def action_copy(self) -> None:
        if self._copy:
            self.app.copy_to_clipboard(self._copy)
            self.app.notify("copied: send it privately")

    def action_close(self) -> None:
        self.dismiss(None)


# ── the command palette: every action, searchable ───────────────────────────

class Actions(Provider):
    async def discover(self) -> Hits:
        app = self.app
        assert isinstance(app, Home)
        for text, help_, fn in app.palette()[:12]:
            yield DiscoveryHit(text, fn, help=help_)

    async def search(self, query: str) -> Hits:
        app = self.app
        assert isinstance(app, Home)
        matcher = self.matcher(query)
        for text, help_, fn in app.palette():
            score = matcher.match(f"{text} {help_}")
            if score > 0:
                yield Hit(score, matcher.highlight(text), fn, help=help_)


# ── the app ──────────────────────────────────────────────────────────────────

class Home(App[None]):
    TITLE = "sniffdog"
    COMMANDS = App.COMMANDS | {Actions}
    CSS = """
    Screen { background: #07120f; }
    #bar { height: 1; background: #064e3b; }
    TabbedContent { height: 1fr; }
    TabPane { padding: 0 0; }
    Tabs { background: #0a1f1a; }
    Tab { color: #9fe8c9; text-style: bold; padding: 0 2; }
    Tab:hover { color: #ffffff; background: #0f3b2e; }
    Tab.-active { color: #03130c; background: #34d399; }
    Tab.-active:hover { color: #03130c; background: #6ee7b7; }
    Underline > .underline--bar { color: #34d399; background: #0f3b2e; }
    .head { height: auto; padding: 0 2; margin: 1 1 0 1; border-left: thick #34d399; background: #0b2a21; }
    #needs { height: auto; padding: 0 2; margin: 0 1; }
    #needs.some { border-left: thick #fbbf24; background: #2a2207; padding: 0 2 0 2; }
    .head.dying { border-left: thick #f87171; background: #3a0f14; }
    .head.died { border-left: thick #fbbf24; background: #3a2a07; }
    .split { height: 1fr; padding: 0 1; }
    DataTable { background: #0a1814; scrollbar-size-vertical: 1; scrollbar-color: #10b981; }
    DataTable > .datatable--header { background: #065f46; color: #ecfdf5; text-style: bold; }
    DataTable > .datatable--even-row { background: #0c201a; }
    DataTable > .datatable--odd-row { background: #0a1814; }
    DataTable > .datatable--cursor { background: #34d399; color: #03130c; text-style: bold; }
    DataTable:blur > .datatable--cursor { background: #10b981; color: #03130c; }
    DataTable > .datatable--hover { background: #0f3b2e; }
    .split DataTable { width: 3fr; height: 1fr; }
    DataTable, .detail, #team-body {
        border: round #10b981; border-title-color: #03130c; border-title-background: #34d399;
        border-title-style: bold;
    }
    DataTable:focus { border: heavy #34d399; }
    .detail { width: 2fr; height: 1fr; padding: 0 1; background: #0b1d18; border: round #22d3ee;
              border-title-background: #22d3ee; }
    #team-body { padding: 0 2; height: auto; background: #0b1d18; margin: 1 1 0 1; border: round #a78bfa;
                 border-title-background: #a78bfa; }
    #team-table, #timeline-table { height: 1fr; margin: 0 1; }
    Footer { background: #064e3b; }
    FooterKey .footer-key--key { background: #34d399; color: #03130c; text-style: bold; padding: 0 1; }
    FooterKey .footer-key--description { padding: 0 2 0 1; }
    FooterKey .footer-key--description { color: #ecfdf5; }
    FooterKey:hover .footer-key--description { color: #34d399; }
    .dialog { width: 72; height: auto; max-height: 90%; padding: 1 2; border: heavy #34d399; background: #0b2a21; }
    .dialog.wide { width: 110; }
    .dialog-title { text-style: bold; color: #34d399; padding-bottom: 1; }
    .dialog-body { padding-bottom: 1; color: #dbe7f5; }
    .field-label { color: #7dd3fc; padding-top: 1; }
    Input { background: #0a0e14; border: tall #26384f; }
    Input:focus { border: tall #10b981; }
    .dialog-buttons { height: auto; align-horizontal: right; padding-top: 1; }
    .dialog-buttons Button { margin-left: 1; border: none; height: 3; background: #1c2a3a; color: #dbe7f5;
                             text-style: bold; }
    .dialog-buttons Button:hover { background: #26384f; }
    .dialog-buttons Button.-primary { background: #10b981; color: #03130c; }
    .dialog-buttons Button.-primary:hover { background: #34d399; }
    .dialog-buttons Button:focus { text-style: bold underline; }
    .muted { color: #8b9bb4; }
    Confirm, Ask, Show { align: center middle; background: #05080c 70%; }
    """
    BINDINGS = [
        *[Binding(str(i + 1), f"tab('{t}')", t.title(), show=False) for i, t in enumerate(TABS)],
        Binding("c", "chat", "chat"),
        Binding("t", "try_change", "try"),
        Binding("a", "approve", "approve"),
        Binding("a", "ask", "ask"),
        Binding("k", "keep", "keep"),
        Binding("u", "undo", "undo"),
        Binding("x", "reject", "reject"),
        Binding("x", "remove", "remove"),
        Binding("m", "mark_read", "mark read"),
        Binding("i", "invite", "invite"),
        Binding("j", "join", "join a team"),
        Binding("l", "leave", "leave team", show=False),
        Binding("o", "connect", "connect"),
        Binding("d", "doctor", "doctor", show=False),
        Binding("r", "refresh", "refresh"),
        Binding("q", "quit", "quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.backend = None
        self.me: dict = {}
        self.brief: dict | None = None
        self.records: list[dict] = []
        self.fixes_: list[dict] = []
        self.inbox_: list[dict] = []
        self.story: list[dict] = []
        self.roster: list[dict] = []
        self.loaded_at = 0.0
        self.problem = ""
        self.items: dict[str, dict[str, Any]] = {}
        self.has_model = True  # table id -> row key -> the item behind the row

    # ── layout ───────────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Static("sniffdog", id="bar")
        with TabbedContent(initial="now"):
            with TabPane("1 Now", id="now"):
                yield Static("[dim]reading what the cluster still remembers…[/]", classes="head", id="now-head")
                yield Static("", id="needs")
                with Horizontal(classes="split"):
                    yield self._table("now-table", "", "what", "", "when")
                    with VerticalScroll(classes="detail"):
                        yield Static("", id="now-detail")
            with TabPane("2 Changes", id="changes"):
                with Horizontal(classes="split"):
                    yield self._table("changes-table", "id", "who", "when", "what changed", "outcome")
                    with VerticalScroll(classes="detail"):
                        yield Static("", id="changes-detail")
            with TabPane("3 Fixes", id="fixes"):
                with Horizontal(classes="split"):
                    yield self._table("fixes-table", "id", "status", "fix", "workload", "updated")
                    with VerticalScroll(classes="detail"):
                        yield Static("", id="fixes-detail")
            with TabPane("4 Inbox", id="inbox"):
                with Horizontal(classes="split"):
                    yield self._table("inbox-table", "", "what", "from", "fix", "when")
                    with VerticalScroll(classes="detail"):
                        yield Static("", id="inbox-detail")
            with TabPane("5 Timeline", id="timeline"):
                yield self._table("timeline-table", "time", "", "where", "what")
            with TabPane("6 Team", id="team"):
                yield Static("", id="team-body")
                yield self._table("team-table", "who", "name", "sees", "role", "access")
        yield Footer()

    @staticmethod
    def _table(tid: str, *cols: str) -> DataTable:
        t = DataTable(id=tid, cursor_type="row", zebra_stripes=True)
        t.add_columns(*cols)
        return t

    def on_resize(self) -> None:
        self.call_after_refresh(self._detail_now)

    def on_mount(self) -> None:
        self.register_theme(Theme(name="sniffdog", primary=ACCENT, secondary="#22d3ee", accent="#34d399",
                                  warning="#fbbf24", error="#f87171", success=ACCENT, foreground="#dbe7f5",
                                  background="#0a0e14", surface="#111a26", panel="#142030", dark=True))
        self.theme = "sniffdog"
        for tid, title in (("now-table", "what died · heading for trouble · on a timer"), ("changes-table", "changes"),
                           ("fixes-table", "fixes"), ("inbox-table", "inbox"), ("timeline-table", "what happened"),
                           ("team-table", "the team")):
            self.query_one(f"#{tid}", DataTable).border_title = title
        for pid in ("now", "changes", "fixes", "inbox"):
            self.query_one(f"#{pid}-detail", Static).parent.border_title = "details"
        self.query_one("#team-body", Static).border_title = "you"
        self.refresh_all()
        self.set_interval(5, self.refresh_changes)   # undo timers count down; teammates keep and undo
        self.set_interval(60, self.refresh_lists)     # fixes, inbox, timeline, team
        self.set_interval(180, self.refresh_brief)    # the cluster read is the slow one
        self.set_interval(1, self._tick_bar)

    # ── loading (worker threads; the screen never waits) ─────────────────

    def refresh_all(self) -> None:
        self.refresh_brief()
        self.refresh_changes()
        self.refresh_lists()

    @work(thread=True, exclusive=True, group="brief", exit_on_error=False)
    def refresh_brief(self) -> None:
        from . import brief_cli, kit

        now = time.time()
        try:
            kit.forget()
            clients = kit.kube(quiet=True)
            b, _ = brief_cli.collect(clients, BRIEF_WINDOW, None, False, False, now)
            result = {"ok": True, "b": b, "context": clients.context, "now": now}
        except Exception as exc:  # noqa: BLE001 - shown on the screen, never a crash
            from backend.harness import kube

            current = kube.current_context()
            problem, fix = kube.explain(exc, context=current)
            result = {"ok": False, "problem": problem, "fix": fix, "now": now, "current": current}
        self.call_from_thread(self._show_brief, result)

    @work(thread=True, exclusive=True, group="changes", exit_on_error=False)
    def refresh_changes(self) -> None:
        from backend.harness import undo as U

        try:
            records = U.all_records(60)
        except Exception:  # noqa: BLE001
            records = []
        try:
            from .evolve import harness

            lessons = harness.history()[:30]
        except Exception:  # noqa: BLE001
            lessons = []
        self.call_from_thread(self._show_changes, records, lessons)

    @work(thread=True, exclusive=True, group="lists", exit_on_error=False)
    def refresh_lists(self) -> None:
        from .backends import CLIError, get_backend
        from .timeline_cli import events

        out: dict[str, Any] = {"problem": ""}
        try:
            self.backend = get_backend()
            out["me"] = self.backend.whoami()
            out["fixes"] = self.backend.fixes(limit=80)
            out["inbox"] = self.backend.inbox(False)
            if out["me"].get("mode") == "team" and out["me"].get("admin"):
                out["roster"] = self.backend._call("GET", "/api/team/users")
        except CLIError as e:
            out["problem"] = str(e)
        except Exception as e:  # noqa: BLE001
            out["problem"] = f"{type(e).__name__}: {e}"
        try:
            from . import llm

            out["model"] = bool(llm.effective_chain(os.environ, llm.LLMConfig.load()))
        except Exception:  # noqa: BLE001
            out["model"] = True  # unknown: do not nag
        try:
            out["story"] = events(time.time() - 3 * 86400)
        except Exception:  # noqa: BLE001
            out["story"] = []
        self.call_from_thread(self._show_lists, out)

    # ── showing ──────────────────────────────────────────────────────────

    def _tick_bar(self) -> None:
        from . import addons

        bar = self.query_one("#bar", Static)
        me = self.me or {}
        ctx = (self.brief or {}).get("context") or (self.brief or {}).get("current") or "no cluster"
        if me.get("mode") == "team":
            who = f"@{me.get('handle', '?')} on the team" + (" (admin)" if me.get("admin") else "")
            sync = addons.sync()
            if sync is not None and not sync.reachable():
                who += " · server not answering"
            if me.get("access_requests"):  # Sniffdog Team: staff access waiting for an admin's decision
                who += f" · {me['access_requests']} access request(s): sniffdog team access"
        else:
            who = f"@{me.get('handle', '?')} solo" if me else "…"
        armed = sum(1 for r in self.records if r.get("status") == "armed")
        unread = sum(1 for i in self.inbox_ if not i.get("read_at"))
        b = (self.brief or {}).get("b") if (self.brief or {}).get("ok") else None
        dying = (b or {}).get("still_dying") or 0
        died = len((b or {}).get("casualties") or [])

        def chip(text: str, colour: str) -> Text:
            return Text.assemble((f" {text} ", f"bold #03130c on {colour}"))

        line = Text()  # assembled from styled pieces: `a + b` would give the whole line a's style
        line += Text.assemble((" ◆ sniffdog ", "bold #03130c on #10b981"), "  ")
        line += Text.assemble(("⎈ ", CYAN), (ctx, f"bold {CYAN}"), "   ")
        line += Text.assemble((who, f"bold {VIOLET}" if me.get("mode") == "team" else "#c9d6e8"), "   ")
        if dying:
            line += chip(f"{dying} still dying", RED) + " "
        elif died:
            line += chip(f"{died} died", AMBER) + " "
        elif b is not None:
            line += chip("all quiet", GREEN) + " "
        if armed:
            line += chip(f"◷ {armed} on a timer", AMBER) + " "
        if unread:
            line += chip(f"✉ {unread} unread", CYAN) + " "
        if self.brief is not None and not self.brief.get("ok"):
            line += chip("no cluster: press o", "#fb923c") + " "
        if not self.has_model:
            line += chip("no model: press o", "#fb923c") + " "
        if self.problem:
            line += Text.assemble((" ⚠ " + self.problem[:60], f"bold {RED}"))
        line += Text.assemble((f"   ↻ {ago(self.loaded_at)}" if self.loaded_at else "   loading…", GREY))
        bar.update(line)

    def _show_brief(self, r: dict) -> None:
        from . import brief_cli

        self.brief = r
        self.loaded_at = time.time()
        head = self.query_one("#now-head", Static)
        if not r["ok"]:
            head.set_class(True, "dying")
            head.update(Text.assemble(("✗ " + r["problem"], f"bold {RED}"), ("  " + r["fix"], GREY),
                                      ("\nShowing what was recorded · ", GREY), ("r", f"bold {GREEN}"),
                                      (" tries again", GREY)))
        else:
            b = r["b"]
            mark, colour = (("●", RED) if b.get("still_dying") else ("●", AMBER) if b.get("casualties")
                            else ("▲", AMBER) if b.get("heading") else ("✓", GREEN))
            head.set_class(bool(b.get("still_dying")), "dying")
            head.set_class(not b.get("still_dying") and bool(b.get("casualties")), "died")
            head.update(Text.assemble((f"{mark} ", f"bold {colour}"), (brief_cli.headline(b, r["context"]),
                                                                        f"bold {colour if colour != GREEN else '#f1f5f9'}")))
        self._fill_now()
        self._show_needs()

    def _show_needs(self) -> None:
        """What waits for a person, first (sniffdog/attention.py). Nothing waiting: nothing shown."""
        from . import attention

        try:
            needs = attention.needs_you(fixes=getattr(self, "fixes_", None), timers=self.records,
                                        inbox=getattr(self, "inbox_", None))
            pane = self.query_one("#needs", Static)
        except Exception:  # noqa: BLE001
            return
        pane.set_class(bool(needs), "some")
        if not needs:
            pane.update("")
            return
        parts = [(f"needs you ({len(needs)})", f"bold {AMBER}")]
        for n in needs[:4]:
            parts += [("\n  " + ("! " if n.urgent else "· "), f"bold {RED if n.urgent else AMBER}"), (n.what, "#f1f5f9"),
                      (f"  {n.action}" + (f" ({n.key})" if n.key else ""), GREY)]
        if len(needs) > 4:
            parts.append((f"\n  and {len(needs) - 4} more", GREY))
        pane.update(Text.assemble(*parts))

    def _now_rows(self) -> list[tuple[str, tuple, Any]]:
        now = time.time()
        rows: list[tuple[str, tuple, Any]] = []
        b = (self.brief or {}).get("b") if (self.brief or {}).get("ok") else None
        for i, c in enumerate((b or {}).get("casualties") or []):
            dot = Text("●", style=f"bold {RED}" if c["still_dying"] else f"bold {AMBER}")
            rows.append((f"c{i}", (dot, Text(c["ref"], style="bold #f1f5f9"),
                                   Text(c["headline"], style=RED if c["still_dying"] else AMBER),
                                   Text(ago(c.get("last"), now), style=GREY)), c))
        for i, h in enumerate((b or {}).get("heading") or []):
            rows.append((f"h{i}", (Text("▲", style=f"bold {AMBER}"), Text(h["ref"], style="bold #f1f5f9"),
                                   Text("heading for trouble", style=AMBER), ""), h))
        for r in self.records:
            if r.get("status") != "armed":
                continue
            left = r.get("deadline", 0) - now
            what = "; ".join(f"{c['name']}: {', '.join(c.get('words') or [])}" for c in r.get("changes") or [])
            from backend.harness.undo import clock_left

            rows.append((f"t{r['id']}", (Text("◷", style=f"bold {CYAN}"), Text(r["id"], style=f"bold {CYAN}"),
                                         what or "-", Text(f"{clock_left(left)} left" if left > 0 else "past its deadline",
                                                           style=f"bold {AMBER}" if 0 < left < 300 else CYAN)), r))
        return rows

    def _fill_now(self) -> None:
        self._fill("now-table", self._now_rows(), empty=("", "nothing died, nothing on a timer", "", ""))
        self._detail_now()

    def _fill(self, tid: str, rows: list[tuple[str, tuple, Any]], empty: tuple | None = None) -> None:
        """Replace a table's rows, keeping the cursor on the same item when it is still there."""
        t = self.query_one(f"#{tid}", DataTable)
        keep = None
        if t.row_count and t.cursor_row is not None:
            try:
                keep = t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value
            except Exception:  # noqa: BLE001
                keep = None
        t.clear()
        items = self.items[tid] = {}
        for key, cells, item in rows:
            t.add_row(*cells, key=key)
            items[key] = item
        if not rows and empty:
            t.add_row(*[Text(x, style="dim") for x in empty], key="-")
        if keep is not None and keep in items:
            t.move_cursor(row=t.get_row_index(keep))

    def _current(self, t: DataTable) -> tuple[str | None, Any]:
        if not t.row_count:
            return None, None
        try:
            key = t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value
        except Exception:  # noqa: BLE001
            return None, None
        return key, self.items.get(t.id or "", {}).get(key)

    def _show_changes(self, records: list[dict], lessons: list[dict] | None = None) -> None:
        from backend.harness import undo as U

        from . import try_cli
        from .addons import me as handle

        self.records = records
        here = handle()
        rows = []
        for r in records:
            what = "; ".join(f"{c['name']}: {', '.join(c.get('words') or [])}" for c in r.get("changes") or []) or "-"
            st = r.get("status")
            out = try_cli._outcome_words(r)
            if st not in (U.ARMED, None) and r.get("updated_by") and r["updated_by"] != here and st != U.EXPIRED:
                out += f" by @{r['updated_by']}"
            style = {U.ARMED: f"bold {CYAN}", U.KEPT: f"bold {GREEN}", U.UNDONE: AMBER, U.AUTO_UNDONE: f"bold {RED}",
                     U.FAILED: f"bold {RED}"}.get(st, GREY)
            mine = (r.get("by") or here) == here
            who = Text("you" if mine else "@" + r["by"], style=GREY if mine else f"bold {VIOLET}")
            rows.append((r["id"], (Text(r["id"], style="bold #f1f5f9"), who, time.strftime("%b %d %H:%M",
                         time.localtime(r.get("created") or 0)), what, Text(out, style=style)), r))
        for h in lessons or []:  # what Sniffdog taught itself (evolve/learn.py): undoable like a change
            key = f"lesson-{h['version']}"
            out = Text("undone", style=AMBER) if h.get("undone") else Text("learned", style=f"bold {VIOLET}")
            rows.append((key, (Text(key, style="bold #f1f5f9"), Text("sniffdog", style=f"bold {VIOLET}"),
                               time.strftime("%b %d %H:%M", time.localtime(h.get("when") or 0)),
                               str(h.get("lesson") or "")[:90], out), {"lesson": h}))
        rows.sort(key=lambda row: -((row[2].get("created") or 0) if "lesson" not in row[2]
                                    else (row[2]["lesson"].get("when") or 0)))
        self._fill("changes-table", rows, empty=("", "", "", "no changes yet: t tries one", ""))
        self._detail_changes()
        if self.query_one(TabbedContent).active == "now":
            self._fill_now()

    def _show_lists(self, out: dict) -> None:
        self.problem = out.get("problem") or ""
        self.has_model = out.get("model", True)
        if out.get("me"):
            self.me = out["me"]
        self.fixes_, self.inbox_ = out.get("fixes") or [], out.get("inbox") or []
        self.story, self.roster = out.get("story") or [], out.get("roster") or []
        self.loaded_at = time.time()
        now = time.time()
        status_style = {"confirmed": f"bold {GREEN}", "refuted": f"bold {RED}", "aborted": f"bold {RED}",
                        "awaiting_approval": f"bold {AMBER}", "running": f"bold {CYAN}", "proposed": AMBER,
                        "rejected": GREY, "inconclusive": VIOLET}
        self._fill("fixes-table", [
            (f["id"], (Text(f["id"], style="bold"), Text(f["status"], style=status_style.get(f["status"], "")),
                       f.get("fix_class") or "", f.get("workload") or "-", ago(f.get("updated_at"), now)), f)
            for f in self.fixes_], empty=("", "", "no fixes yet", "", ""))
        kinds = {"share": "shared", "mention": "mentioned you", "assigned": "assigned", "verdict": "verdict",
                 "approval_needed": "needs approval"}
        self._fill("inbox-table", [
            (i["id"], (Text("●" if not i.get("read_at") else " ", style=f"bold {ACCENT}"), kinds.get(i["kind"], i["kind"]),
                       "@" + i["sender"] if i.get("sender") else "", i["contract_id"], ago(i.get("created_at"), now)), i)
            for i in self.inbox_], empty=("", "nothing here", "", "", ""))
        from .timeline_cli import MARKS
        from .addons import me as handle

        here = handle()
        rows = []
        for n, e in enumerate(reversed(self.story)):
            mark, style, _ = MARKS.get(e["kind"], ("·", "dim", e["kind"]))
            who = f"@{e['by']} " if e.get("by") and e["by"] != here and e["kind"] != "death" else ""
            rows.append((f"e{n}", (time.strftime("%a %H:%M", time.localtime(e["at"])), Text(mark, style=style),
                                   Text(e["workload"] or "", style="bold"),
                                   Text(who, style="dim") + Text(e["words"]) + Text(f"  {e.get('ref') or ''}", style="dim")),
                         e))
        self._fill("timeline-table", rows, empty=("", "", "", "nothing recorded in the last 3 days"))
        self._show_team()
        self._detail_fixes()
        self._detail_inbox()
        self._show_needs()
        self.refresh_bindings()

    def _show_team(self) -> None:
        me, body = self.me or {}, self.query_one("#team-body", Static)
        if self.problem and not me:
            body.update(Text.from_markup(f"[bold red]✗[/] {escape(self.problem)}"))
        elif me.get("mode") == "team":
            from backend.harness import journal

            left = journal.waiting()
            scope = ", ".join(me["namespaces"]) if me.get("namespaces") is not None else "every namespace"
            lines = [f"[bold]@{escape(me['handle'])}[/] on {escape(str(me.get('server')))}"
                     + (" [dim](admin)[/]" if me.get("admin") else ""),
                     f"[dim]you see[/] {escape(scope)}",
                     f"[yellow]{left} journal entries waiting for the server[/]" if left else
                     "[dim]your history is in sync with the team[/]"]
            if self.problem:
                lines.append(f"[bold red]✗[/] {escape(self.problem)}")
            lines.append("[dim]" + ("i invite someone · x remove the selected person · " if me.get("admin") else "")
                         + "l leave the team on this machine[/]")
            body.update(Text.from_markup("\n".join(lines)))
        else:
            body.update(Text.from_markup(
                f"[bold]@{escape(me.get('handle', '?'))}[/] [dim]solo: nothing leaves this machine[/]\n\n"
                "[bold]j[/] join a team with the invite an admin sent you (sdi_...)\n"
                "[dim]teams need Sniffdog Team: https://sniffdog.dev/pricing (sniffdog team install)[/]"))
        now = time.time()
        rows = []
        for p in self.roster:
            if p.get("kind") == "agent":
                continue
            exp = p.get("token_expires_at")
            access = ("removed or expired" if not p.get("active") else
                      f"{max(0, (exp - now) / 86400):.0f} days left" if exp else "active")
            rows.append((p["handle"], (Text("@" + p["handle"], style="bold"), p.get("name") or "",
                                       ", ".join(p["namespaces"]) if p.get("namespaces") is not None else "everything",
                                       "admin" if p.get("admin") else "", access), p))
        self._fill("team-table", rows)
        self.query_one("#team-table", DataTable).display = bool(rows)  # solo, or not an admin: nothing to list

    # ── detail panes ─────────────────────────────────────────────────────

    def _detail_now(self) -> None:
        from . import brief_cli

        key, item = self._current(self.query_one("#now-table", DataTable))
        pane = self.query_one("#now-detail", Static)
        if item is None:
            pane.update("")
            return
        now = (self.brief or {}).get("now") or time.time()
        width = max(40, (pane.parent.size.width if pane.parent else 0) - 3) if pane.parent and pane.parent.size.width             else 60  # the brief's own words, wrapped to this pane
        if key.startswith("c"):
            text = rich_text(lambda con: brief_cli.render_casualty(con, item, now), width)
            hint = "\n\n[dim]enter runs the next step (you see it first) · a asks the agent about it[/]" \
                if item.get("next_step") else "\n\n[dim]a asks the agent about it[/]"
            pane.update(text + Text.from_markup(hint))
        elif key.startswith("h"):
            pane.update(rich_text(lambda con: brief_cli.render_heading(con, [item], now), width)
                        + Text.from_markup("\n\n[dim]enter runs the next step (you see it first)[/]"))
        else:
            pane.update(self._change_text(item) + Text.from_markup("\n\n[dim]k keep it · u undo it now[/]"))

    @staticmethod
    def _change_text(r: dict) -> Text:
        from . import try_cli

        lines = [f"[bold]{escape(r['id'])}[/]  {escape(try_cli._outcome_words(r))}",
                 f"[dim]namespace[/] {escape(r.get('namespace') or '')}   [dim]by[/] @{escape(r.get('by') or '?')}"]
        if r.get("command"):
            lines.append(f"[dim]command[/]   {escape(r['command'])}")
        for c in r.get("changes") or []:
            lines.append(f"  [yellow]▲[/] [bold]{escape(c['name'])}[/] {escape(', '.join(c.get('words') or []))}")
        if r.get("reason"):
            lines.append(f"[dim]{escape(r['reason'])}[/]")
        timer = r.get("cluster_timer") or {}
        if r.get("status") == "armed":
            lines.append("[dim]the cluster undoes it at the deadline even if every terminal closes[/]"
                         if timer.get("armed") else "[yellow]only its terminal will undo it at the deadline[/]")
        return Text.from_markup("\n".join(lines))

    def _detail_changes(self) -> None:
        _, r = self._current(self.query_one("#changes-table", DataTable))
        pane = self.query_one("#changes-detail", Static)
        if r is None:
            pane.update("")
            return
        if "lesson" in r:
            pane.update(self._lesson_text(r["lesson"]))
            return
        hint = "\n\n[dim]k keep · u undo now[/]" if r.get("status") == "armed" else ""
        pane.update(self._change_text(r) + Text.from_markup(hint))

    @staticmethod
    def _lesson_text(h: dict) -> Text:
        from .evolve import cases

        case = cases.load(h.get("case", "")) if h.get("case") else None
        lines = [f"[bold]lesson {h['version']}[/]  {'[yellow]undone[/]' if h.get('undone') else 'in use'}",
                 escape(str(h.get("lesson") or ""))]
        if case:
            lines += ["", f"[dim]learned from[/] {escape(case.question[:120])}",
                      f"[dim]because[/]      {escape('; '.join(case.went_wrong())[:200])}"]
        checks = h.get("checks") or {}
        if checks.get("reason"):
            lines.append(f"[dim]checked[/]      {escape(checks['reason'])}, on {len(checks.get('rows') or {})} "
                         "replayed incidents")
        if not h.get("undone"):
            lines.append("\n[dim]u undo this lesson[/]")
        return Text.from_markup("\n".join(lines))

    def _lesson_selection(self) -> dict | None:
        if self._tab() != "changes":
            return None
        _, item = self._selected("changes-table")
        return item["lesson"] if item and "lesson" in item and not item["lesson"].get("undone") else None

    def _detail_fixes(self) -> None:
        _, f = self._current(self.query_one("#fixes-table", DataTable))
        pane = self.query_one("#fixes-detail", Static)
        if f is None:
            pane.update("")
            return
        lines = [f"[bold]{escape(f['id'])}[/]  {escape(f['status'])}",
                 f"[dim]fix[/]       {escape(f.get('fix_class') or '')} on {escape(f.get('workload') or '-')}",
                 f"[dim]because[/]   {escape(f.get('hypothesis') or '')}"]
        if f.get("approved_by"):
            lines.append(f"[dim]approved[/]  @{escape(f['approved_by'])}")
        if f.get("assignees"):
            lines.append("[dim]owners[/]    " + ", ".join("@" + escape(a) for a in f["assignees"]))
        if f.get("comments"):
            lines.append(f"[dim]comments[/]  {f['comments']}")
        if (f.get("pr") or {}).get("url"):
            lines.append(f"[dim]pull request[/] {escape(f['pr']['url'])}")
        hint = "enter opens it"
        if f["status"] in ("proposed", "awaiting_approval"):
            hint += " · a approve (the test runs) · x reject"
        pane.update(Text.from_markup("\n".join(lines) + f"\n\n[dim]{hint}[/]"))

    def _detail_inbox(self) -> None:
        _, i = self._current(self.query_one("#inbox-table", DataTable))
        pane = self.query_one("#inbox-detail", Static)
        if i is None:
            pane.update("")
            return
        fx = i.get("fix") or {}
        lines = [f"[bold]{escape(i['contract_id'])}[/]  {escape(fx.get('status') or '')}",
                 f"[dim]{escape(fx.get('fix_class') or '')} on {escape(fx.get('workload') or '-')}[/]"]
        if i.get("note"):
            lines += ["", escape(i["note"])]
        pane.update(Text.from_markup("\n".join(lines) + "\n\n[dim]enter opens the fix · m marks everything read[/]"))

    @on(DataTable.RowHighlighted)
    def highlighted(self, event: DataTable.RowHighlighted) -> None:
        {"now-table": self._detail_now, "changes-table": self._detail_changes, "fixes-table": self._detail_fixes,
         "inbox-table": self._detail_inbox}.get(event.data_table.id or "", lambda: None)()
        self.refresh_bindings()

    @on(DataTable.RowSelected)
    def selected(self, event: DataTable.RowSelected) -> None:
        tid = event.data_table.id
        key, item = self._current(event.data_table)
        if item is None:
            return
        if tid == "now-table":
            if key.startswith("t"):
                self.action_keep()
            elif item.get("next_step"):
                self._next_step(item)
            else:
                self.notify("no next step to run for this one: a asks the agent")
        elif tid == "fixes-table":
            self.run_cli("fix", item["id"])
        elif tid == "inbox-table":
            self.run_cli("fix", item["contract_id"])
        elif tid == "timeline-table" and str(item.get("ref", "")).startswith("ch_"):
            self.action_tab("changes")

    @on(TabbedContent.TabActivated)
    def tab_changed(self) -> None:
        self.refresh_bindings()

    # ── which keys mean something here (the footer shows only those) ────

    def _tab(self) -> str:
        try:
            return self.query_one(TabbedContent).active
        except Exception:  # noqa: BLE001
            return "now"

    def _selected(self, tid: str) -> tuple[str | None, Any]:
        try:
            return self._current(self.query_one(f"#{tid}", DataTable))
        except Exception:  # noqa: BLE001
            return None, None

    def _armed_selection(self) -> dict | None:
        tab = self._tab()
        if tab == "now":
            key, item = self._selected("now-table")
            return item if key and key.startswith("t") else None
        if tab == "changes":
            _, item = self._selected("changes-table")
            return item if item and item.get("status") == "armed" else None
        return None

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        tab, team = self._tab(), (self.me or {}).get("mode") == "team"
        admin = team and bool((self.me or {}).get("admin"))
        if action == "keep":
            return self._armed_selection() is not None
        if action == "undo":
            return self._armed_selection() is not None or self._lesson_selection() is not None
        if action in ("approve", "reject"):
            _, f = self._selected("fixes-table") if tab == "fixes" else (None, None)
            return bool(f) and f["status"] in ("proposed", "awaiting_approval")
        if action == "ask":
            return not (tab == "fixes" and self.check_action("approve", parameters))
        if action == "remove":  # never yourself: an admin could lock the team out of its last admin
            _, p = self._selected("team-table") if tab == "team" else (None, None)
            return admin and p is not None and p.get("handle") != (self.me or {}).get("handle")
        if action == "mark_read":
            return tab == "inbox" and any(not i.get("read_at") for i in self.inbox_)
        if action == "invite":
            return tab == "team" and admin
        if action == "join":
            return tab == "team" and not team
        if action == "leave":
            return tab == "team" and team
        return True

    # ── actions ──────────────────────────────────────────────────────────

    def action_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab
        self.query_one(f"#{tab}-table", DataTable).focus()

    def action_refresh(self) -> None:
        self.notify("refreshing", timeout=1.5)
        self.refresh_all()

    def run_cli(self, *args: str, pause: bool = True, title: str = "") -> None:
        """Run a Sniffdog command in the plain terminal (the chat, a canary, `try` need all of it), then come back."""
        # by function, not `-m sniffdog`: in the release build the package is one compiled module
        cmd = [sys.executable, "-c", "import sys; from sniffdog.cli import main; sys.exit(main())", *args]
        with self.suspend():
            print(f"\n  \033[2m─ sniffdog {' '.join(shlex.quote(a) for a in args)}\033[0m\n", flush=True)
            env = {**os.environ, "SNIFFDOG_RECOVER": "off", "SNIFFDOG_HOME_SCREEN": "off"}
            try:
                code = subprocess.call(cmd, env=env)
            except KeyboardInterrupt:
                code = 130
            if pause:
                try:
                    input(f"\n  \033[2m{'done' if code == 0 else 'finished'} · press Enter to go back to sniffdog\033[0m ")
                except (EOFError, KeyboardInterrupt):
                    pass
        self.refresh_all()

    def _next_step(self, item: dict) -> None:
        step = item["next_step"]
        body = Text.from_markup(f"[bold]{escape(step)}[/]" + (f"\n\n[dim]{escape(item['next_note'])}[/]"
                                                              if item.get("next_note") else ""))

        def go(ok: bool | None) -> None:
            if ok:
                self.run_cli(*cli_args(step))
        self.push_screen(Confirm("Run the next step?", body, "Run it"), go)

    def action_chat(self) -> None:
        self.run_cli("chat", pause=False)

    def action_doctor(self) -> None:
        self.run_cli("doctor")

    def action_connect(self) -> None:
        self.run_cli("connect")

    def action_try_change(self) -> None:
        def go(v: dict | None) -> None:
            if v and v.get("cmd"):
                self.run_cli("try", "--", *shlex.split(v["cmd"]))
        self.push_screen(Ask("Try a change under an undo timer", [
            ("cmd", "the command that changes something", "kubectl -n shop set env deploy/checkout POOL_SIZE=40")],
            note="It runs now and reverts by itself unless you keep it. The cluster holds the timer too, so it "
                 "fires even if this terminal closes.", ok="Try it"), go)

    def action_approve(self) -> None:
        if self._tab() == "fixes":
            _, f = self._selected("fixes-table")
            if f and f["status"] in ("proposed", "awaiting_approval"):
                def go(ok: bool | None) -> None:
                    if ok:
                        self.run_cli("review", f["id"], "--approve", "--yes")
                self.push_screen(Confirm(f"Approve {f['id']}?", Text.from_markup(
                    f"{escape(f.get('fix_class') or '')} on [bold]{escape(f.get('workload') or '-')}[/]\n"
                    f"[dim]{escape(f.get('hypothesis') or '')}[/]\n\nThe test starts at once and you watch it here."),
                    "Approve and test"), go)

    def action_ask(self) -> None:
        about = ""
        key, item = self._selected("now-table") if self._tab() == "now" else (None, None)
        if item and key and key.startswith("c"):
            about = f"why did {item['ref']} {'keep dying' if item.get('still_dying') else 'die'}?"

        def ask(v: dict | None) -> None:
            if v and v.get("q"):
                self.run_cli("ask", v["q"])
        self.push_screen(Ask("Ask the agent", [("q", "your question", about or "why is shop/checkout slow?")],
                             note="It investigates read-only and answers here. For a conversation, press c.",
                             ok="Ask"), ask)
        if about:
            self.call_after_refresh(lambda: self._prefill(about))

    def _prefill(self, text: str) -> None:
        try:
            box = self.screen.query_one("#f-q", Input)
            box.value = text
            box.cursor_position = len(text)
        except Exception:  # noqa: BLE001
            pass

    def action_keep(self) -> None:
        r = self._armed_selection()
        if r is not None:
            self.run_cli("try", "keep", r["id"])

    def action_undo(self) -> None:
        lesson = self._lesson_selection()
        if lesson is not None:
            def forget(ok: bool | None) -> None:
                if ok:
                    from backend.harness import journal

                    from .evolve import harness

                    harness.undo(lesson["version"])
                    journal.write("learned.undone", f"lesson undone: {str(lesson.get('lesson'))[:200]}",
                                  ref=f"lesson-{lesson['version']}")
                    self.refresh_changes()
            self.push_screen(Confirm(f"Undo lesson {lesson['version']}?", self._lesson_text(lesson), "Undo it"),
                             forget)
            return
        r = self._armed_selection()
        if r is None:
            return

        def go(ok: bool | None) -> None:
            if ok:
                self.run_cli("try", "undo", r["id"])
        self.push_screen(Confirm(f"Undo {r['id']} now?", self._change_text(r), "Undo it"), go)

    def action_remove(self) -> None:
        if self._tab() == "team":
            _, p = self._selected("team-table")
            if p:
                def go(ok: bool | None) -> None:
                    if ok:
                        self._team_call("DELETE", f"/api/team/users/{p['handle']}/token",
                                        done=f"@{p['handle']} can no longer reach the team")
                self.push_screen(Confirm(f"Remove @{p['handle']}'s access now?",
                                         "Their fixes, comments and history stay. You can let them back in with a "
                                         "new invite (sniffdog team reissue).", "Remove"), go)

    def action_reject(self) -> None:
        _, f = self._selected("fixes-table")
        if not f:
            return

        def go(v: dict | None) -> None:
            if v and v.get("reason"):
                self._reject(f["id"], v["reason"])
            elif v is not None:
                self.notify("a reason is needed to reject", severity="warning")
        self.push_screen(Ask(f"Reject {f['id']}", [("reason", "why (the agent learns from it)",
                                                     "e.g. the pool is not the bottleneck")], ok="Reject"), go)

    @work(thread=True, exit_on_error=False)
    def _reject(self, cid: str, reason: str) -> None:
        try:
            self.backend.review(cid, approve=False, reason=reason)
            self.call_from_thread(self.notify, f"{cid} rejected")
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, str(e), severity="error")
        self.call_from_thread(self.refresh_lists)

    def action_mark_read(self) -> None:
        self._mark_read()

    @work(thread=True, exit_on_error=False)
    def _mark_read(self) -> None:
        try:
            n = self.backend.mark_read()
            self.call_from_thread(self.notify, f"{n} marked read")
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, str(e), severity="error")
        self.call_from_thread(self.refresh_lists)

    @work(thread=True, exit_on_error=False)
    def _team_call(self, method: str, path: str, *, json: dict | None = None, done: str = "",
                   then: Callable[[Any], None] | None = None) -> None:
        try:
            res = self.backend._call(method, path, **({"json": json} if json is not None else {}))
            if then:
                self.call_from_thread(then, res)
            elif done:
                self.call_from_thread(self.notify, done)
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, str(e), severity="error", timeout=8)
        self.call_from_thread(self.refresh_lists)

    def action_invite(self) -> None:
        from . import addons

        def go(v: dict | None) -> None:
            if not v or not v.get("handle"):
                return
            spaces = [s.strip() for s in (v.get("ns") or "").replace(",", " ").split() if s.strip()] or None
            server = (self.me or {}).get("server", "")

            def show(res: dict) -> None:
                invite = addons.need().invite_for(server, res["token"])
                self.push_screen(Show(f"@{res['handle']} can join · sees {', '.join(spaces) if spaces else 'everything'}",
                                      Text.from_markup("Send them this line, privately (it is their password):\n\n"
                                                       f"[bold]sniffdog login {invite}[/]\n\n[dim]Shown once. Lost? "
                                                       f"sniffdog team reissue {escape(res['handle'])}[/]"),
                                      copy=f"sniffdog login {invite}"))
            self._team_call("POST", "/api/team/users", json={"handle": v["handle"], "namespaces": spaces},
                            then=show)
        self.push_screen(Ask("Invite someone", [("handle", "their handle", "priya"),
                                                ("ns", "namespaces they may see (blank: all)", "shop payments")],
                             ok="Invite"), go)

    def action_join(self) -> None:
        def go(v: dict | None) -> None:
            if v and v.get("invite"):
                self._join(v["invite"])
        self.push_screen(Ask("Join a team", [("invite", "the invite an admin sent you", "sdi_...")],
                             note="From then on your try, tune and sandbox history goes to the team, and you see "
                                  "theirs. What you did before stays on this machine.", ok="Join"), go)

    @work(thread=True, exit_on_error=False)
    def _join(self, invite: str) -> None:
        from . import addons
        from .backends import CLIError

        try:
            me = addons.need().join(invite, welcome=False)
            server = me.get("server", "")
            self.call_from_thread(self.notify, f"you are @{me['handle']} on {server}")
        except CLIError as e:
            self.call_from_thread(self.notify, str(e), severity="error", timeout=8)
        except Exception as e:  # noqa: BLE001 - a refused login stops with typer.Exit
            self.call_from_thread(self.notify, str(e) or "could not join: check the invite and the server",
                                  severity="error", timeout=8)
        self.call_from_thread(self.refresh_all)

    def action_leave(self) -> None:
        def go(ok: bool | None) -> None:
            if ok:
                self._leave()
        self.push_screen(Confirm("Leave the team on this machine?",
                                 "Nothing on the server is deleted; you can join again with an invite.", "Leave"), go)

    @work(thread=True, exit_on_error=False)
    def _leave(self) -> None:
        from backend.harness import journal

        from .backends import CREDENTIALS

        journal.flush()
        left = journal.waiting()
        try:
            CREDENTIALS.unlink()
        except OSError:
            pass
        self.call_from_thread(self.notify, "solo again" + (f": {left} entries never reached the server" if left else ""))
        self.call_from_thread(self.refresh_all)

    # ── the palette ──────────────────────────────────────────────────────

    def palette(self) -> list[tuple[str, str, Callable[[], None]]]:
        from functools import partial

        items: list[tuple[str, str, Callable[[], None]]] = [
            ("Chat with the agent", "a conversation: it investigates and proposes fixes", self.action_chat),
            ("Ask one question", "read-only answer", self.action_ask),
            ("Try a change", "any command, under an undo timer", self.action_try_change),
            ("Refresh", "read everything again", self.action_refresh),
            ("Doctor", "check the model, cluster, permissions, metrics", self.action_doctor),
            ("Connect", "find clusters, metrics, models and your team on this machine", self.action_connect),
        ]
        for i, t in enumerate(TABS):
            items.append((f"Go to {t.title()}", f"key {i + 1}", partial(self.action_tab, t)))
        b = (self.brief or {}).get("b") if (self.brief or {}).get("ok") else None
        for c in (b or {}).get("casualties") or []:
            if c.get("next_step"):
                items.append((f"Next step for {c['ref']}", c["next_step"], partial(self._next_step, c)))
        for h in (b or {}).get("heading") or []:
            if h.get("next_step"):
                items.append((f"Next step for {h['ref']} (heading for trouble)", h["next_step"],
                              partial(self._next_step, h)))
        for r in self.records:
            if r.get("status") == "armed":
                items.append((f"Keep {r['id']}", "keep the change on its timer", partial(self.run_cli, "try", "keep",
                                                                                       r["id"])))
                items.append((f"Undo {r['id']}", "put it back now", partial(self.run_cli, "try", "undo", r["id"])))
        for f in self.fixes_:
            items.append((f"Open fix {f['id']}", f"{f.get('fix_class') or ''} on {f.get('workload') or '-'} "
                                                f"({f['status']})", partial(self.run_cli, "fix", f["id"])))
            if f["status"] in ("proposed", "awaiting_approval"):
                items.append((f"Approve fix {f['id']}", "the test runs on a copy first",
                              partial(self.run_cli, "review", f["id"], "--approve", "--yes")))
            items.append((f"Receipt for {f['id']}", "the fix receipt (Markdown)", partial(self.run_cli, "report",
                                                                                          f["id"])))
        team = (self.me or {}).get("mode") == "team"
        if team and (self.me or {}).get("admin"):
            items.append(("Invite someone", "prints the line they paste to join", self.action_invite))
        if team:
            items.append(("Leave the team on this machine", "back to solo", self.action_leave))
        else:
            items.append(("Join a team", "paste the invite an admin sent you", self.action_join))
        items += [("Brief as HTML", "write brief.html in this folder", partial(self.run_cli, "brief", "--html",
                                                                              "brief.html")),
                  ("Shift handover", "Markdown: what is still open, what happened", partial(self.run_cli, "brief",
                                                                                           "--handover")),
                  ("Quit", "leave sniffdog", self.exit)]
        return items


def wanted() -> bool:
    """Open the home screen for a bare `sniffdog`? Only for a person at a real terminal."""
    if os.getenv("SNIFFDOG_HOME_SCREEN", "on").strip().lower() in ("off", "0", "false", "no"):
        return False
    if sys.stdin.isatty() and sys.stdout.isatty():
        return True
    from .cli import _msys_terminal

    return _msys_terminal(sys.stdin) and _msys_terminal(sys.stdout)  # Git Bash: a real terminal seen as a pipe


def run() -> None:
    Home().run()
