"""``sniffdog``: the fix tracker, receipts and team inbox in your terminal.

Solo, everything runs in this process against the local fix memory. After ``sniffdog login``
the same commands talk to a team server, so shares, comments and approvals reach teammates.

    sniffdog fixes --status running          what's live right now
    sniffdog fixes --by @rahul --since 7d    what Rahul approved or owns this week
    sniffdog fix fc_9a1c                     details, comments, the causal proof
    sniffdog report fc_9a1c -o fix.html      tamper-evident receipt (html | md | json)
    sniffdog share fc_9a1c @priya --note "same leak hit payments last week"
    sniffdog inbox
    sniffdog review fc_9a1c --approve        runs the canary (causal when possible)
    sniffdog verify fix.html                 check a receipt someone sent you, offline
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

import click
import typer
from rich.console import Console
from typer.core import TyperGroup
from rich.markup import escape
from rich.console import Group
from rich.panel import Panel
from rich.text import Text
from rich.table import Table

from .backends import CLIError, get_backend
from .cost import BudgetExceeded
from .llm import make_meter
from .ui import HOW_IT_RUNS, make_console, proof_bar

for _stream in (sys.stdout, sys.stderr):  # Windows pipes default to cp1252 and choke on arrows/box characters
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

class _Commands(TyperGroup):
    """Short forms for what people type most, and a suggestion instead of a bare "No such command"."""

    ALIASES = {
        "approve": ["review", "--approve"], "reject": ["review", "--reject"],
        "keep": ["try", "keep"], "undo": ["try", "undo"],
        "timeline": ["brief", "--timeline"], "handover": ["brief", "--handover"], "postmortem": ["brief", "--postmortem"],
        "invite": ["team", "add"], "join": ["login"],
    }

    def resolve_command(self, ctx, args):
        if args and args[0] in self.ALIASES and args[0] not in self.commands:
            args = [*self.ALIASES[args[0]], *args[1:]]
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError:
            import difflib

            name = args[0] if args else ""
            names = [n for n, c in self.commands.items() if not getattr(c, "hidden", False)] + list(self.ALIASES)
            close = difflib.get_close_matches(name, names, n=2, cutoff=0.75)
            if not close:
                raise
            raise click.UsageError(f"No such command '{name}'. Did you mean "
                                   + " or ".join(f"'{c}'" for c in close) + "?", ctx) from None


app = typer.Typer(cls=_Commands, rich_markup_mode="rich",
                  help="Sniffdog: fixes that prove they work.\n\nRun [bold]sniffdog[/] with no command for the home "
                       "screen. On a new machine it first finds what it can connect to ([bold]sniffdog connect[/] "
                       "does that again any time); [bold]sniffdog doctor[/] checks everything in depth.")
console = make_console()


def _version(value: bool) -> None:
    if value:
        from . import __version__

        typer.echo(f"sniffdog {__version__}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def _default(ctx: typer.Context,
             version: bool = typer.Option(False, "--version", callback=_version, is_eager=True,
                                          help="Show the version and exit.")):
    from . import connect

    connect.apply_saved()  # the cluster and metrics `sniffdog connect` chose (a variable you set still wins)
    if ctx.invoked_subcommand not in _NO_RECOVERY:
        _recover_interrupted_tests()
        _send_team_records()
    if ctx.invoked_subcommand is None:
        from . import tui

        if tui.wanted():
            _register_first_run()  # the one-time, optional email offer, in the plain terminal before the screen opens
            if not connect.ran_before():  # first launch: find the cluster, model and team, then open the screen
                from . import connect_cli

                connect_cli.run(first_run=True)
            tui.run()  # the home screen; `sniffdog chat` opens the chat directly
        else:
            chat(model=None, resume=None)


# commands that must start instantly or own stdout (the MCP server speaks JSON on it)
_NO_RECOVERY = {"mcp", "legacy", "setup", "register", "unregister", "login", "logout", "connect"}


def _team_note(backend) -> None:
    """One muted line when the team's records could not be read (server away, team read-only)."""
    note = getattr(backend, "team_note", None)
    if note:
        console.print(f"[muted]{escape(note)}[/]")


def _send_team_records() -> None:
    """On a team, records that waited for the server (it could not be reached) go with the next command."""
    from . import addons

    addons.flush()


def _recover_interrupted_tests() -> None:
    """A test whose process died mid-way leaves its copies in the cluster. The next command cleans up, and says so.

    The check is one read of the local fix memory, so it costs nothing when there is nothing to do. It never
    blocks or fails the command the person asked for, and it reports on stderr so `--json` output stays clean.
    SNIFFDOG_RECOVER=off turns it off.
    """
    from . import backends

    if os.getenv("SNIFFDOG_RECOVER", "").strip().lower() in ("off", "0", "false", "no"):
        return
    try:
        path = backends._default_path("SNIFFDOG_MEMORY_DB", "runs/fix_memory.sqlite3", "memory.sqlite3")
        if "://" in path or not Path(path).is_file():
            return
        import sqlite3

        con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
        try:
            unfinished = con.execute("SELECT 1 FROM attempts WHERE status='running' LIMIT 1").fetchone()
        finally:
            con.close()
        if not unfinished or backends.someone_is_testing(path):
            return
        err = make_console(stderr=True)
        err.print("[muted]an earlier test did not finish (its process stopped); cleaning up…[/]")
        results = backends.LocalBackend().recover_interrupted()
    except Exception:  # noqa: BLE001 - cleaning up must never stop the command that was asked for
        return
    for r in results:
        cid = escape(str(r["contract_id"]))
        if r["recovered"]:
            err.print(f"  [ok]✓[/] {cid}: {escape(r['detail'] or 'test copies removed')}")
        else:
            err.print(f"  [yellow]⚠[/] {cid} could not be cleaned up ({escape(r['detail'] or 'unknown reason')}). "
                      "Its test copies may still be running: connect the cluster and run any sniffdog command, or "
                      "check the workload yourself.")


def _register_first_run() -> None:
    """The first run offers registration, once. It is optional (Enter skips it), it never
    blocks a non-interactive run, and it is not offered to someone who has turned usage statistics off."""
    from . import telemetry

    preset = os.getenv("SNIFFDOG_EMAIL", "").strip()
    if telemetry.registered():
        return
    if preset and telemetry.valid_email(preset):
        telemetry.register(preset)
        return
    if telemetry.declined() or not _can_prompt():
        return
    if not telemetry.stats_enabled():  # DO_NOT_TRACK or SNIFFDOG_TELEMETRY=off: don't ask for an email either
        return
    console.print("[accent]sniffdog[/]  [muted]fixes that prove they work[/]\n")
    console.print("Welcome to Sniffdog: free and open source. Register your email to hear about releases "
                  "and the paid team plan, or press Enter to skip.")
    console.print(f"[muted]{escape(telemetry.NOTICE)}[/]\n")
    while True:
        email = typer.prompt("Email (optional, Enter to skip)", default="", show_default=False).strip()
        if not email:
            telemetry.decline()
            console.print("  [muted]skipped; `sniffdog register` does it later[/]\n")
            return
        if telemetry.valid_email(email):
            break
        console.print("  [bad]that does not look like an email address (Enter skips)[/]")
    name = typer.prompt("Name (optional)", default="", show_default=False).strip()
    company = typer.prompt("Company (optional)", default="", show_default=False).strip()
    telemetry.register(email, name, company)
    console.print(f"  [ok]✓[/] registered as {escape(email.lower())}\n")


def _can_prompt() -> bool:
    """Is a person at the keyboard (rather than a pipe or a CI job)?"""
    return sys.stdin.isatty() and sys.stdout.isatty()


_MSYS_PTY = re.compile(r"\\(msys|cygwin)-[0-9a-f]+-pty\d+-(from|to)-master$")


def _msys_terminal(stream) -> bool:
    """Is this stream a Git Bash (MSYS2/Cygwin) terminal window?

    Those terminals reach a native Windows program as a named pipe, so ``isatty()`` says no even with a person
    typing. The pipe's name tells them apart from the ordinary pipe an agent's or a script's shell gives us.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        handle = msvcrt.get_osfhandle(stream.fileno())
        size = 1024

        class FileNameInfo(ctypes.Structure):
            _fields_ = [("length", wintypes.DWORD), ("name", wintypes.WCHAR * size)]

        info = FileNameInfo()
        get = ctypes.windll.kernel32.GetFileInformationByHandleEx
        get.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        get.restype = wintypes.BOOL
        if not get(handle, 2, ctypes.byref(info), ctypes.sizeof(info)):  # 2 = FileNameInfo
            return False
        name = ctypes.wstring_at(ctypes.addressof(info) + FileNameInfo.name.offset, info.length // 2)
        return bool(_MSYS_PTY.search(name))
    except Exception:  # noqa: BLE001 - not a file handle, or not Windows enough: treat as no terminal
        return False


def _require_person(action: str) -> None:
    """Approving a test or a production change is a person's decision: refuse when nobody is at a terminal.

    An AI agent that shells out to `sniffdog review --approve --yes` has no terminal, so it is stopped here
    whether or not the Claude Code guard is installed. A pipeline that really should approve on its own says
    so with SNIFFDOG_UNATTENDED_APPROVE=1.
    """
    if _can_prompt() or os.getenv("SNIFFDOG_UNATTENDED_APPROVE", "").strip().lower() in ("1", "true", "yes", "on"):
        return
    if _msys_terminal(sys.stdin) and _msys_terminal(sys.stdout):
        return  # Git Bash on Windows: a real terminal that Windows reports as a pipe
    console.print(f"[red]error:[/] {action} needs a person at a terminal, and this run has none. Run the command "
                  "yourself in a terminal. For a pipeline that is meant to approve unattended, set "
                  "SNIFFDOG_UNATTENDED_APPROVE=1.")
    raise typer.Exit(1)


def _tool_line(name: str, args: dict) -> None:
    from .ui import call_line

    console.print(f"  [dim]› {escape(call_line(name, args))}[/]")


def _show_notes(notes, scope: str | None) -> None:
    from .memory import age

    items = notes.list(scope)
    if not items:
        console.print("Nothing remembered yet.")
        console.print("[muted]Tell the agent something lasting about your systems, or add it yourself: "
                      "[/]sniffdog memory add \"checkout is owned by the payments team\"")
        return
    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
    t.add_column(style="muted", no_wrap=True)
    t.add_column(overflow="fold")
    t.add_column(style="muted", no_wrap=True)
    for n in items:
        where = n["scope"] or "everywhere"
        t.add_row(n["id"], escape(n["text"]), f"{escape(where)} · {age(n['created_at'])}")
    console.print(t)


def _slash(ui, cmd: str, arg: str, notes=None, scope: str = "") -> str | None:
    """In-chat commands; returns "exit" to leave the chat."""
    if cmd in ("/exit", "/quit"):
        return "exit"
    if cmd in ("/memory", "/remember", "/forget"):
        if notes is None:
            console.print("[dim]memory is not available in this session[/]")
        elif cmd == "/memory":
            _show_notes(notes, scope)
        elif not arg.strip():
            console.print(f"[dim]usage: {escape(cmd)} {'<note>' if cmd == '/remember' else '<id>'}[/]")
        elif cmd == "/remember":
            saved = notes.add(arg, scope)
            console.print(f"[ok]remembered[/] [muted]{saved['id']}[/] {escape(saved['text'])}")
        else:
            console.print("forgotten" if notes.forget(arg) else f"[dim]no note {escape(arg.strip())}; /memory lists them[/]")
        return None
    if cmd == "/help":
        ui.help()
    elif cmd == "/clear":
        console.clear()
    elif cmd == "/doctor":
        from . import doctor

        with console.status("[muted]checking…[/]", spinner="dots"):
            checks = doctor.run_all(deep=False)
        doctor.render(console, checks)
    elif cmd == "/fixes":
        _run(lambda: fixes(status=None, by=None, since=None, service=None, limit=15, as_json=False))
    elif cmd == "/fix" and arg.strip():
        _run(lambda: fix(arg.strip(), as_json=False))
    elif cmd == "/scorecard":
        from .referee_cli import scorecard

        scorecard()
    elif cmd == "/verdict" and arg.strip():
        from .referee_cli import status

        status(arg.strip())
    elif cmd in ("/fix", "/verdict"):
        console.print(f"[dim]usage: {escape(cmd)} <id>[/]")
    else:
        console.print(f"[dim]unknown command {escape(cmd)}; /help lists them[/]")
    return None


def _in_background(fn):
    """Run ``fn`` in a daemon thread and return a future for it (must be called inside a running event loop).

    Not the loop's default executor: leaving the chat must not wait for a thread that is still importing."""
    import asyncio
    import threading

    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def settle(setter, value):
        if not future.done():
            setter(value)

    def run():
        try:
            result, setter = fn(), future.set_result
        except BaseException as exc:  # noqa: BLE001 - handed to whoever awaits it
            result, setter = exc, future.set_exception
        try:
            loop.call_soon_threadsafe(settle, setter, result)
        except RuntimeError:
            pass  # the chat was closed before this finished

    future.add_done_callback(lambda f: f.cancelled() or f.exception())  # never "exception was never retrieved"
    threading.Thread(target=run, daemon=True).start()
    return future


@app.command(rich_help_panel="Start here")
def chat(model: Optional[str] = typer.Option(None, help="provider:model, e.g. anthropic:claude-sonnet-5-5"),
         resume: Optional[str] = typer.Option(None, help="continue an earlier session id")):
    """The on-call agent: investigates read-only, plans verifiable fixes, and asks before changing anything."""
    import asyncio
    import html
    import os
    import uuid
    from contextlib import AsyncExitStack

    from . import doctor, llm, telemetry
    from .backends import HOME
    from .ui import ACCENT, SLASH_COMMANDS, ChatUI

    def configured() -> list[str]:
        return [model] if model else llm.effective_chain(os.environ, llm.LLMConfig.load())

    _register_first_run()
    specs = configured()
    if not specs:
        if not _can_prompt():
            console.print("[red]error:[/] no model configured. Run `sniffdog setup` and paste an API key (it takes a "
                          "minute), or set SNIFFDOG_AGENT_MODEL=provider:model.")
            raise typer.Exit(1)
        # nothing is set up and a person is here: connect a model now instead of sending them to another command
        from . import setup_cli

        console.print("[accent]sniffdog[/]  [muted]fixes that prove they work[/]\n")
        console.print("First, a model for the agent to think with (one minute).")
        if not setup_cli.guided(llm.KeyStore(), llm.LLMConfig.load()):
            raise typer.Exit(1)
        console.print()
        specs = configured()
    usable, skipped, errors = llm.plan_chain(specs)
    if not usable:  # said now, not after the first question
        console.print("[red]error:[/] " + escape(errors[0] if len(errors) == 1 else
                                                 "none of the configured models can be used: " + "; ".join(errors)))
        raise typer.Exit(1)
    thread = resume or f"s-{uuid.uuid4().hex[:8]}"

    def load():
        """The agent's libraries take seconds to import. This runs while the person types their first question."""
        from . import agent as agent_mod

        return agent_mod, agent_mod.model_chain(model)

    def look() -> list:
        try:
            return doctor.preflight()
        except Exception:  # noqa: BLE001 - a failed check must never keep the chat from opening
            return []

    async def loop():
        loading = _in_background(load)
        with console.status("[muted]connecting…[/]", spinner="dots", spinner_style=ACCENT):
            checks = await _in_background(look)  # which cluster, which metrics: a second or two
            backend = get_backend()
            try:
                me = await asyncio.to_thread(backend.whoami)
            except CLIError:
                me = {}
        meter = make_meter()
        ui = ChatUI(console, thread=thread, handle=me.get("handle", "?"), mode=me.get("mode", "?"),
                    model=usable[0], meter=meter, checks=checks)
        state = {c.name: c.ok for c in checks}
        telemetry.event("session", provider=usable[0].split(":")[0], cluster_ok=state.get("cluster"),
                        metrics_ok=state.get("metrics"), resumed=bool(resume))
        for spec in skipped:
            console.print(f"  [muted]skipping {escape(spec)} - run `sniffdog setup` to add its key[/]")
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
        if interactive:
            from prompt_toolkit import PromptSession
            from prompt_toolkit.completion import WordCompleter
            from prompt_toolkit.formatted_text import HTML
            from prompt_toolkit.history import FileHistory

            HOME.mkdir(parents=True, exist_ok=True)
            prompt = PromptSession(
                history=FileHistory(str(HOME / "chat-history")),
                completer=WordCompleter(list(SLASH_COMMANDS), sentence=True),
                bottom_toolbar=lambda: HTML(f"<b>{html.escape(ui.toolbar())}</b>"),  # a context name may hold & or <
                complete_while_typing=False)

        async def read(text: str) -> str:
            if interactive:
                return await prompt.prompt_async(text)
            console.print(escape(text), end="")  # piped input: plain lines, no line editor
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                raise EOFError
            console.print(escape(line.rstrip()))  # a pipe does not echo: show what was asked, so the log reads as a transcript
            return line.rstrip(chr(10))

        async def ask(text: str) -> str:
            if interactive:
                return await PromptSession().prompt_async(text)
            return await read(text)

        async def approve(req: dict) -> dict:
            return await ui.approve(req, ask)

        engine: dict = {}
        from .memory import Notes

        notes = Notes()  # what the agent was told in earlier sessions, for the cluster this one talks to
        scope = ui.cluster_name() if ui.cluster_name() not in ("", "no cluster") else ""

        async with AsyncExitStack() as stack:
            async def ready():
                """The agent, built the first time it is needed (its libraries have been loading meanwhile)."""
                if not engine:
                    agent_mod, chain = await loading
                    saver = await stack.enter_async_context(agent_mod.checkpointer_cm())
                    session = agent_mod.Session(backend=backend, notes=notes, scope=scope)
                    session.on_event = ui.canary_event
                    engine["agent"] = agent_mod.build_agent(
                        chain.primary, session, saver, fallbacks=chain.fallbacks, primary_spec=chain.primary_spec,
                        on_switch=ui.switched, meter=meter, environment=doctor.environment_text(checks))
                    for note in getattr(chain, "notes", []):  # fallbacks moved back for bad tool calls
                        console.print(f"  [muted]{escape(note)}[/]")
                    engine["turn"] = agent_mod.turn
                return engine["agent"], engine["turn"]

            ui.banner()
            interrupts = 0
            while True:
                try:
                    text = (await read("› ")).strip()
                    interrupts = 0
                except EOFError:
                    console.print(f"[dim]bye. resume with: sniffdog chat --resume {thread}[/]")
                    return
                except KeyboardInterrupt:
                    interrupts += 1
                    if interrupts >= 2:
                        console.print(f"[dim]bye. resume with: sniffdog chat --resume {thread}[/]")
                        return
                    console.print("[dim](ctrl-c again or ctrl-d to exit)[/]")
                    continue
                if not text:
                    continue
                if text.startswith("/"):
                    cmd, _, arg = text.partition(" ")
                    try:
                        handled = _slash(ui, cmd, arg, notes, scope)
                    except typer.Exit:  # a command reported its own error; stay in the chat
                        continue
                    if handled == "exit":
                        console.print(f"[dim]bye. resume with: sniffdog chat --resume {thread}[/]")
                        return
                    continue
                ui.turn_started()
                try:
                    with ui.thinking():
                        agent, turn = await ready()
                        await turn(agent, thread, text, approve=approve, on_message=ui.message,
                                   on_tool=ui.tool, on_result=ui.result, on_token=ui.token)
                except KeyboardInterrupt:
                    ui.interrupted()
                except BudgetExceeded as exc:
                    console.print(f"  [change]⚠ {escape(str(exc))}[/]")
                except CLIError as exc:  # the model could not be set up (a key removed since the chat opened)
                    console.print(f"[bad]error:[/] {escape(str(exc))}")
                except Exception as exc:  # the model or a tool failed: say so, keep the session
                    console.print(f"[bad]✗[/] {escape(llm.explain_failure(exc))}")
                    console.print("  [muted]The session is saved: ask again, or /doctor to check connections.[/]")
                finally:
                    ui.turn_finished()

    asyncio.run(loop())


@app.command(rich_help_panel="Start here")
def ask(question: str, model: Optional[str] = typer.Option(None),
        as_json: bool = typer.Option(False, "--json", help="machine-readable transcript")):
    """Headless: answer one question. Any change the agent wants is rejected (approve it with sniffdog review)."""
    import asyncio
    import uuid

    from . import agent as agent_mod
    from . import doctor
    from .agent import Session, build_agent, checkpointer_cm, turn

    chain = _run(lambda: agent_mod.model_chain(model))
    meter = make_meter()
    transcript: list[dict] = []

    def switched(frm: str, to: str, reason: str) -> None:
        transcript.append({"switched": {"from": frm, "to": to, "reason": reason}})
        if not as_json:
            console.print(f"  [yellow]⚠[/] {escape(frm)} is unavailable ({escape(reason)}); continuing on {escape(to)}")

    async def reject(req: dict) -> dict:
        transcript.append({"approval_rejected": req["name"], "args": req.get("args")})
        return {"type": "reject", "message": "headless run: no human present to approve changes. Report the "
                                             "contract id so a human can run `sniffdog review <id> --approve`."}

    async def go():
        async with checkpointer_cm() as saver:
            environment = doctor.environment_text(await asyncio.to_thread(doctor.preflight))
            from backend.harness import kube

            from .memory import Notes

            agent = build_agent(chain.primary, Session(notes=Notes(), scope=kube.current_context()), saver,
                                fallbacks=chain.fallbacks, primary_spec=chain.primary_spec, on_switch=switched,
                                meter=meter, environment=environment)
            await turn(agent, f"ask-{uuid.uuid4().hex[:8]}", question, approve=reject,
                       on_message=lambda m: transcript.append({"assistant": m}),
                       on_tool=lambda n, a: (transcript.append({"tool": n, "args": a}),
                                             None if as_json else _tool_line(n, a)))

    try:
        asyncio.run(go())
    except BudgetExceeded as exc:
        console.print(f"[yellow]stopped:[/] {escape(str(exc))}")
        raise typer.Exit(1) from None
    except Exception as exc:  # provider/auth/billing failure: one line, not a traceback
        from .llm import explain_failure

        console.print(f"[red]error:[/] {escape(explain_failure(exc))}")
        raise typer.Exit(1) from None
    usage = {"tokens": meter.tokens, "usd": round(meter.usd, 6), "model_calls": meter.calls,
             "unpriced": sorted(meter.unpriced)}
    if as_json:
        typer.echo(json.dumps([*transcript, {"usage": usage}], indent=2, default=str))
        return
    for t in transcript:
        if "tool" in t or "switched" in t:
            continue  # already streamed live
        elif "assistant" in t:
            console.print(escape(t["assistant"]))
        else:
            console.print(f"  [yellow]rejected[/] {t['approval_rejected']} (headless)")
    if meter.calls:
        console.print(f"[dim]↳ {meter.summary()}[/]")

STATUS_STYLE = {
    "confirmed": ("✔", "green"), "refuted": ("✘", "red"), "aborted": ("■", "red"), "inconclusive": ("?", "yellow"),
    "rejected": ("⊘", "magenta"), "running": ("◷", "cyan"), "awaiting_approval": ("✋", "yellow"),
    "proposed": ("·", "white"), "blocked": ("⛔", "red"), "failed_to_apply": ("!", "red"),
}
INBOX_KIND = {"share": "shared", "mention": "mentioned you", "assigned": "assigned", "verdict": "verdict",
              "approval_needed": "needs approval"}


def _fix_name(fix_class: str) -> str:
    failure, _, kinds = (fix_class or "").partition(":")
    return kinds.replace("_", " ") if failure == "unknown" and kinds else (fix_class or "-")


def _status(s: str) -> str:
    icon, color = STATUS_STYLE.get(s, ("·", "white"))
    return f"[{color}]{icon} {s.replace('_', ' ')}[/]"


def _ago(ts: float | None) -> str:
    if not ts:
        return "-"
    d = max(0, time.time() - ts)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= n:
            return f"{int(d // n)}{unit} ago"
    return "just now"


def _since(text: str | None) -> float | None:
    if not text:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([mhdw])", text.strip().lower())
    if not m:
        raise typer.BadParameter("use a duration like 30m, 12h, 7d or 2w")
    return time.time() - float(m.group(1)) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]


def _complete_fix(incomplete: str) -> list[tuple[str, str]]:
    """Tab completion: fix ids, with what each one is."""
    try:
        items = get_backend().fixes(limit=60)
    except Exception:  # noqa: BLE001 - completion must never print an error
        return []
    return [(f["id"], f"{f['status']}: {f.get('fix_class') or ''} on {f.get('workload') or '-'}") for f in items
            if f["id"].startswith(incomplete)]


def _choose_fix(contract_id: Optional[str], verb: str, statuses: tuple[str, ...] | None = None) -> str:
    """The fix id given, or one picked from a list (arrow keys). Without a terminal the id is required."""
    if contract_id:
        return contract_id
    items = _run(lambda: get_backend().fixes(limit=40))
    if statuses:
        items = [f for f in items if f["status"] in statuses]
    if not items:
        console.print(f"[muted]no fixes to {verb}{' right now' if statuses else ' yet'}.[/]")
        raise typer.Exit(1)
    if not _can_prompt():
        console.print("[red]error:[/] give the fix id (`sniffdog fixes` lists them)")
        raise typer.Exit(2)
    from .connect_cli import pick

    choice = pick(f"Which fix to {verb}?", [
        (f["id"], f"{f['id']}  {f['status']:<18} {f.get('fix_class') or ''} on {f.get('workload') or '-'}")
        for f in items])
    if not choice:
        raise typer.Exit(1)
    return choice


def _choose_teammate() -> str:
    people = []
    b = get_backend()
    if getattr(b, "mode", "") == "team":
        try:
            people = [u["handle"] for u in b._call("GET", "/api/team/users") if u.get("kind") != "agent"]
        except CLIError:
            people = []
    if not people or not _can_prompt():
        return typer.prompt("Share with (@handle)").strip()
    from .connect_cli import pick

    choice = pick("Share with whom?", [(h, "@" + h) for h in people])
    if not choice:
        raise typer.Exit(1)
    return choice


def _run(fn):
    try:
        return fn()
    except CLIError as e:
        console.print(f"[red]error:[/] {escape(str(e))}")
        raise typer.Exit(1) from None


def _out(data, as_json: bool) -> bool:
    if as_json:
        typer.echo(json.dumps(data, indent=2, default=str))
    return as_json


@app.command(rich_help_panel="Start here")
def register(email: Optional[str] = typer.Option(None, "--email", help="the email to register (asked when omitted)"),
             name: str = typer.Option("", "--name"), company: str = typer.Option("", "--company")):
    """Register or change the email this install is registered with (optional)."""
    from . import telemetry

    if email is None:
        console.print(f"[muted]{escape(telemetry.NOTICE)}[/]")
        email = typer.prompt("Email")
    try:
        telemetry.register(email, name, company)
    except ValueError as exc:
        console.print(f"[red]error:[/] {escape(str(exc))}")
        raise typer.Exit(1) from None
    console.print(f"[ok]✓[/] registered as {escape(email.strip().lower())}")


@app.command(rich_help_panel="Start here")
def unregister(yes: bool = typer.Option(False, "--yes", "-y", help="do not ask for confirmation")):
    """Delete your email and this install's usage records from sniffdog.dev, and the registration kept here."""
    from . import telemetry

    if not yes and _can_prompt() and not typer.confirm(
            "Delete your registration and this install's usage records from sniffdog.dev?"):
        raise typer.Exit(1)
    if telemetry.unregister():
        console.print("[ok]✓[/] deleted from sniffdog.dev, and the registration on this machine is removed")
        if telemetry.stats_enabled():
            console.print("[muted]Usage statistics continue under a new random ID. SNIFFDOG_TELEMETRY=off stops them.[/]")
    else:
        console.print("[yellow]⚠[/] the registration on this machine is removed, but sniffdog.dev could not be "
                      "reached, so its copy is not deleted yet. Run `sniffdog unregister` again when you are online, "
                      "or write to hello@sniffdog.dev.")
        raise typer.Exit(1)


@app.command(rich_help_panel="Team")
def whoami():
    """Who you are to Sniffdog, where your workspace lives, and whether the team has everything you did."""
    me = _run(lambda: get_backend().whoami())
    where = me.get("server") or me.get("memory")
    console.print(f"[bold]@{me['handle']}[/] ({'team' if me['mode'] == 'team' else 'solo'}) · {escape(str(where))}"
                  + (" [muted](admin)[/]" if me.get("admin") and me["mode"] == "team" else ""))
    if me.get("namespaces") is not None:
        console.print(f"namespaces: {', '.join(me['namespaces'])}")
    if me.get("watching"):
        console.print(f"watching: {', '.join(me['watching'])}")
    if me["mode"] == "team":
        from . import addons

        addons.need().whoami_lines(me, console)
    else:
        console.print("[muted]solo: nothing leaves this machine. Teams: Sniffdog Team (https://sniffdog.dev/pricing)[/]")


@app.command(rich_help_panel="Fixes")
def fixes(status: Optional[str] = typer.Option(None, help="proposed, awaiting_approval, running, confirmed, ..."),
          by: Optional[str] = typer.Option(None, help="@handle: approved or owns the fix"),
          since: Optional[str] = typer.Option(None, help="30m, 12h, 7d, 2w"),
          service: Optional[str] = typer.Option(None, help="deployment, ns/deployment or ns/*"),
          limit: int = 30, as_json: bool = typer.Option(False, "--json")):
    """The fix tracker: every fix and where it is in its lifecycle."""
    b = get_backend()
    items = _run(lambda: b.fixes(status=status, by=by, since=_since(since), service=service, limit=limit))
    if _out(items, as_json):
        return
    _team_note(b)
    if not items:
        if status or by or since or service:
            console.print("no fixes match")
        else:
            console.print("No fixes yet.")
            console.print("[muted]Describe a symptom to the agent ([/]sniffdog[muted]), or let another AI agent submit "
                          "its fixes ([/]sniffdog referee connect claude[muted]).[/]")
        return
    counts: dict[str, int] = {}
    for f in items:
        counts[f["status"]] = counts.get(f["status"], 0) + 1
    console.print("[dim]" + f"{len(items)} fix{'es' if len(items) != 1 else ''} · "
                  + " · ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted(counts.items())) + "[/]")
    rows = []
    for f in items:
        who = f["approved_by"] or (", ".join("@" + a for a in f["assignees"]) or "-")
        status = _status(f["status"]) + (f" [dim]· PR {f['pr']['state']}[/]" if f.get("pr") else "")
        rows.append((f["id"], status, escape(_fix_name(f["fix_class"])), escape(f["workload"] or "-"),
                     f["evidence"] or "-", escape(who), _ago(f["updated_at"]),
                     f"💬{f['comments']}" if f["comments"] else ""))
    t = Table(box=None, header_style="bold dim", pad_edge=False)
    for i, col in enumerate(("ID", "STATUS", "FIX", "WORKLOAD", "EVIDENCE", "BY", "UPDATED", "")):
        if col in ("FIX", "WORKLOAD", "BY"):  # the descriptive columns give way on a narrow terminal
            t.add_column(col, no_wrap=True, overflow="ellipsis")
        else:  # an id is for copying and a state for scanning: never cut short
            width = max([len(col), *(Text.from_markup(r[i]).cell_len for r in rows)])
            t.add_column(col, no_wrap=True, min_width=width)
    for r in rows:
        t.add_row(*r)
    console.print(t)


@app.command(rich_help_panel="Fixes")
def fix(contract_id: Optional[str] = typer.Argument(None, help="the fix id (left out: pick from a list)",
                                                     autocompletion=_complete_fix), as_json: bool = typer.Option(False, "--json")):
    """One fix: the hypothesis, the change, the proof, and the conversation around it."""
    contract_id = _choose_fix(contract_id, "open")
    d = _run(lambda: get_backend().fix(contract_id))
    if _out(d, as_json):
        return
    c = d["contract"]
    lines = [
        f"{_status(d['status'])}   [bold]{escape(_fix_name(d['fix_class']))}[/] on {escape(d['workload'] or '-')}"
        f"   evidence: {d['evidence'] or '-'}   approved by: {escape(d['approved_by'] or '-')}",
        "",
        f"[bold]hypothesis[/] {escape(c['hypothesis'])}",
        "[bold]change[/]     " + escape("; ".join(f"{a['kind']}({a['target']})" for a in c["actions"])),
        "[bold]predicts[/]   " + escape("; ".join(f"{e['metric']} {e['comparator']} {e['value']:g} within "
                                                  f"{e['within_seconds']}s" for e in c["expectations"])),
    ]
    if d.get("verdict"):
        lines += ["", f"[bold]verdict[/]    {escape(d['verdict'])}"]
    proofs = []
    for metric, j in (d.get("causal") or {}).items():
        if isinstance(j, dict) and j.get("effect") is not None:
            lines.append(f"[bold]proof[/]      {metric}: benefit {j['effect']:+.1%} vs control "
                         f"(95% CS {j['lower']:+.1%}..{j['upper']:+.1%}, {j['batches']} batches)")
            proofs.append(proof_bar(j["lower"], j["upper"], j["effect"]))
    if d.get("awaiting_approval"):
        lines += ["", "[yellow]awaiting approval:[/] " + escape("; ".join(d["awaiting_approval"]))]
    if d["assignees"]:
        lines.append("[bold]owners[/]     " + ", ".join("@" + a for a in d["assignees"]))
    if d["watchers"]:
        lines.append("[bold]watchers[/]   " + ", ".join("@" + w for w in d["watchers"]))
    pr = d.get("pr")
    if pr:
        lines.append(f"[bold]gitops[/]     {escape(str(pr.get('state')))} "
                     + escape(pr.get("url") or pr.get("note") or "") + (f" ({escape(pr['file'])})" if pr.get("file") else ""))
    receipt = d.get("receipt") or {}
    state = (f"#{receipt['seq']} sealed" if receipt.get("issued") else
             "final, sealed when first exported" if receipt.get("final") else "draft until a verdict")
    lines.append(f"[bold]receipt[/]    {state}   → sniffdog report {contract_id} -o fix.html")
    body = [Text.from_markup("\n".join(lines))]
    for bar in proofs:
        body.append(Text("-100% ", style="dim") + bar + Text(" +100%  (│ no effect, ● estimate)", style="dim"))
    console.print(Panel(Group(*body), title=f"[bold]{contract_id}[/]", title_align="left"))
    for s in d["shares"]:
        console.print(f"  [dim]{_ago(s['created_at'])}[/] @{s['sender']} shared with @{s['recipient']}"
                      + (f": {escape(s['note'])}" if s["note"] else ""))
    for cm in d["comments"]:
        console.print(f"  [dim]{_ago(cm['created_at'])}[/] [bold]@{cm['author']}[/] {escape(cm['body'])}")


@app.command(rich_help_panel="Fixes")
def report(contract_id: Optional[str] = typer.Argument(None, help="the fix id (left out: pick from a list)",
                                                     autocompletion=_complete_fix),
           output: Optional[Path] = typer.Option(None, "-o", "--output", help="write to a file (.html/.md/.json)"),
           fmt: Optional[str] = typer.Option(None, "--format", help="html | md | json (default from -o, else md)")):
    """The fix receipt: story, causal proof, outcome, memory and an integrity hash. Doubles as a CAB record."""
    contract_id = _choose_fix(contract_id, "show the receipt of")
    from backend.harness import receipts

    r = _run(lambda: get_backend().receipt(contract_id))
    fmt = fmt or ({".html": "html", ".htm": "html", ".json": "json"}.get(output.suffix.lower(), "md")
                  if output else "md")
    text = {"html": receipts.render_html, "md": receipts.render_markdown,
            "json": lambda x: json.dumps(x, indent=2, ensure_ascii=False, default=str)}[fmt](r)
    if output:
        output.write_text(text, encoding="utf-8")
        sealed = "sealed receipt #" + str(r["integrity"]["seq"]) if r.get("integrity") else "draft (no verdict yet)"
        console.print(f"wrote {output} ({fmt}, {sealed})")
    else:
        typer.echo(text)


@app.command(rich_help_panel="Team")
def share(contract_id: Optional[str] = typer.Argument(None, help="the fix id (left out: pick from a list)",
                                                     autocompletion=_complete_fix),
          to: Optional[str] = typer.Argument(None, help="@teammate (left out: pick one)"),
          note: str = typer.Option("", "--note", "-n")):
    """Send a fix (and its receipt) to a teammate's inbox."""
    contract_id = _choose_fix(contract_id, "share")
    to = to or _choose_teammate()
    item = _run(lambda: get_backend().share(contract_id, to, note))
    console.print(f"shared {contract_id} with [bold]@{item['recipient']}[/]")


@app.command(rich_help_panel="Team")
def inbox(show_all: bool = typer.Option(False, "--all", help="include items already read"),
          keep_unread: bool = typer.Option(False, "--keep-unread", help="do not mark shown items read"),
          as_json: bool = typer.Option(False, "--json")):
    """Fixes shared with you, mentions, assignments, and verdicts on services you watch."""
    b = get_backend()
    items = _run(lambda: b.inbox(not show_all))
    if _out(items, as_json):
        return
    _team_note(b)
    if not items:
        console.print("inbox zero")
        console.print("[muted]Fixes shared with you, mentions, and verdicts on services you watch "
                      "([/]sniffdog watch <service>[muted]) land here.[/]")
        return
    for it in items:
        f = it["fix"]
        who = f"@{it['sender']} " if it.get("sender") else ""
        unread = "[bold cyan]●[/] " if not it.get("read_at") else "  "
        console.print(f"{unread}[dim]{_ago(it['created_at'])}[/] {who}{INBOX_KIND.get(it['kind'], it['kind'])} "
                      f"[bold]{f['id']}[/] {_status(f['status'])} {escape(f['fix_class'])} on {escape(f['workload'] or '-')}")
        if it.get("note"):
            console.print(f"     {escape(it['note'])}")
    if not keep_unread:
        _run(lambda: b.mark_read())


@app.command(rich_help_panel="Team")
def comment(contract_id: str, body: str):
    """Comment on a fix; @mentions land in that person's inbox."""
    _run(lambda: get_backend().comment(contract_id, body))
    console.print("commented")


@app.command(rich_help_panel="Team")
def assign(contract_id: str, handle: str):
    """Make someone an owner of a fix."""
    _run(lambda: get_backend().assign(contract_id, handle))
    console.print(f"assigned {contract_id} to @{handle.lstrip('@')}")


@app.command(rich_help_panel="Fixes")
def review(contract_id: Optional[str] = typer.Argument(None, help="the fix id (left out: pick from a list)",
                                                     autocompletion=_complete_fix),
           approve: bool = typer.Option(False, "--approve", help="approve: the canary starts"),
           reject: bool = typer.Option(False, "--reject"),
           reason: str = typer.Option("", "--reason", help="required to reject"),
           yes: bool = typer.Option(False, "--yes", "-y", help="do not ask for confirmation")):
    """Approve (runs the canary, causal when the fix is splittable) or reject a fix with a reason."""
    if approve and reject:
        raise typer.BadParameter("choose one of --approve or --reject")
    contract_id = _choose_fix(contract_id, "review", ("proposed", "awaiting_approval"))
    if not approve and not reject:  # asked, not refused: a person at a terminal picks
        from .connect_cli import pick

        what = pick(f"{contract_id}: approve or reject?", [("approve", "approve: the test runs on a copy first"),
                                                         ("reject", "reject, with a reason"), ("cancel", "cancel")],
                    "approve") if _can_prompt() else None
        if what not in ("approve", "reject"):
            raise typer.BadParameter("choose --approve or --reject") if not _can_prompt() else typer.Exit(1)
        approve, reject = what == "approve", what == "reject"
    if reject and not reason.strip() and _can_prompt():
        reason = typer.prompt("Why reject it (the agent learns from this)").strip()
    if approve:
        _require_person("approving a fix")
    b = get_backend()
    if approve and not yes:
        d = _run(lambda: b.fix(contract_id))
        console.print(f"{escape(d['fix_class'])} on {escape(d['workload'] or '-')}: "
                      + escape("; ".join(f"{a['kind']}({a['target']})" for a in d["contract"]["actions"])))
        console.print(f"[muted]{escape(HOW_IT_RUNS)}[/]")
        if not typer.confirm("Approve and start the canary? This changes the cluster"):
            raise typer.Exit(1)

    from .ui import CanaryView, outcome_card

    if approve:
        view = CanaryView(console, title=contract_id)
        with view.live():
            result = _run(lambda: b.review(contract_id, approve=True, reason=reason, on_event=view.feed))
    else:  # a rejection is instant: no timeline
        result = _run(lambda: b.review(contract_id, approve=False, reason=reason, on_event=None))
    outcome = result.get("outcome") or result.get("status")
    outcome_card(console, contract_id, result,
                 _status(outcome) if outcome in STATUS_STYLE else escape(str(outcome)))


gitops_app = typer.Typer(help="Verified fixes as GitOps pull requests.", no_args_is_help=True)
app.add_typer(gitops_app, name="gitops", rich_help_panel="Other agents and Git")


@gitops_app.command("sync")
def gitops_sync():
    """Check open fix PRs now: merged or closed -> restore Argo CD self-heal and record it."""
    changes = _run(lambda: get_backend().gitops_sync())
    if not changes:
        console.print("no open fix PRs changed state")
    for ch in changes:
        color = "green" if ch["state"] == "merged" else "yellow"
        console.print(f"{ch['contract_id']}: [{color}]PR {ch['state']}[/]" + (f"  {escape(ch['note'])}" if ch.get("note") else ""))


@app.command(rich_help_panel="Team")
def watch(service: str, stop: bool = typer.Option(False, "--stop", help="stop watching")):
    """Hear about approvals needed and verdicts on a service (deployment, ns/deployment or ns/*)."""
    now = _run(lambda: get_backend().watch(service, on=not stop))
    console.print("watching: " + (", ".join(now) or "nothing"))


@app.command(rich_help_panel="Fixes")
def verify(path: Optional[Path] = typer.Argument(None, help="a receipt (.html/.json); omit to check the ledger")):
    """Check a receipt someone sent you (offline), or the whole receipt ledger."""
    from backend.harness import receipts

    if path:
        problems = receipts.verify(receipts.extract(path.read_text(encoding="utf-8")))
        if problems:
            for p in problems:
                console.print(f"[red]✘[/] {escape(p)}")
            raise typer.Exit(1)
        console.print("[green]✔[/] intact: content and chain hashes match"
                      " (to prove it is in the ledger, compare its chain hash with the server's)")
        return
    res = _run(lambda: get_backend().verify())
    if res["ok"]:
        console.print(f"[green]✔[/] ledger intact: {res['receipts']} receipt(s), head {res['head'][:16]}…")
    else:
        for p in res["problems"]:
            console.print(f"[red]✘[/] {escape(p)}")
        raise typer.Exit(1)


@app.command(hidden=True, context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def legacy(ctx: typer.Context):
    """The original monitoring CLI (watch / scan / fix / status / history)."""
    backend_dir = Path(__file__).resolve().parent.parent / "backend"
    if backend_dir.exists():
        sys.path.insert(0, str(backend_dir))
    try:
        from sniffdog_cli import main as legacy_main
    except ImportError:
        console.print("The legacy monitoring CLI is not part of this install. It runs from a source checkout.")
        raise typer.Exit(1) from None

    sys.argv = ["sniffdog legacy", *ctx.args]
    legacy_main()


memory_app = typer.Typer(help="What the agent remembers about your systems between sessions (kept on this machine).",
                         invoke_without_command=True)
app.add_typer(memory_app, name="memory", rich_help_panel="Start here")


def _memory_scope(everywhere: bool) -> str:
    if everywhere:
        return ""
    from backend.harness import kube

    return kube.current_context()


@memory_app.callback()
def memory_list(ctx: typer.Context, all_clusters: bool = typer.Option(False, "--all", help="notes for every cluster")):
    """List the notes for the current cluster (and the ones that apply everywhere)."""
    if ctx.invoked_subcommand is None:
        from .memory import Notes

        _show_notes(Notes(), None if all_clusters else _memory_scope(False))


@memory_app.command("add")
def memory_add(note: str, everywhere: bool = typer.Option(False, "--everywhere", help="applies on every cluster")):
    """Keep a fact for the agent: who owns a service, what must not be touched, where things run."""
    from .memory import Notes

    try:
        saved = Notes().add(note, _memory_scope(everywhere))
    except ValueError as exc:
        console.print(f"[red]error:[/] {escape(str(exc))}")
        raise typer.Exit(1) from None
    console.print(f"[ok]remembered[/] [muted]{saved['id']}[/] {escape(saved['text'])}"
                  f"  [muted]({escape(saved['scope'] or 'everywhere')})[/]")


@memory_app.command("forget")
def memory_forget(note_id: str):
    """Drop a note by its id (shown by `sniffdog memory`)."""
    from .memory import Notes

    if not Notes().forget(note_id):
        console.print(f"[red]error:[/] no note {escape(note_id)}")
        raise typer.Exit(1)
    console.print("forgotten")


from .setup_cli import setup as _setup  # noqa: E402

app.command("setup", rich_help_panel="Start here")(_setup)

from .doctor import doctor as _doctor  # noqa: E402

app.command("doctor", rich_help_panel="Start here")(_doctor)

from .referee_cli import referee_app  # noqa: E402

app.add_typer(referee_app, name="referee", rich_help_panel="Other agents and Git")

from .brief_cli import register as _register_brief  # noqa: E402
from .try_cli import register as _register_try  # noqa: E402
from .tune_cli import register as _register_tune  # noqa: E402
from .sandbox_cli import register as _register_sandbox  # noqa: E402

from .connect_cli import connect_cmd  # noqa: E402

app.command("connect", rich_help_panel="Start here")(connect_cmd)

from .addons import register as _register_team  # noqa: E402

_register_team(app)  # `team install`; with Sniffdog Team installed, login, logout and the team commands

_register_brief(app)
_register_try(app)
_register_tune(app)
_register_sandbox(app)


@app.command(rich_help_panel="Other agents and Git")
def mcp(agent: Optional[str] = typer.Option(None, "--agent", help="the connected agent using this server (local)")):
    """Serve Sniffdog to another agent over MCP (stdio): submit fixes, read verdicts, see the scorecard."""
    from .mcp import serve

    serve(agent)


# the help screen lists its groups in the order a new user needs them, wherever the commands are defined above
_HELP_ORDER = ["Start here", "Changes", "Fixes", "Team", "Other agents and Git"]
_FIRST = ["connect", "chat", "brief", "doctor", "ask"]  # within a group, what a new user reaches for first


def _help_key(c):
    name = c.name or (c.callback.__name__ if c.callback else "")
    panel = _HELP_ORDER.index(c.rich_help_panel) if c.rich_help_panel in _HELP_ORDER else len(_HELP_ORDER)
    return panel, _FIRST.index(name) if name in _FIRST else len(_FIRST)


app.registered_commands.sort(key=_help_key)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
