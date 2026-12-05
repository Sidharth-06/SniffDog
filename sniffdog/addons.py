"""The one place the open-source CLI meets Sniffdog Team, the paid add-on.

Sniffdog Team (the private, compiled package ``sniffdog_team``) adds team work: logging in to a team, sharing fix
records and history, approvals by teammates, the team key. The open-source CLI carries none of that code. It asks
this module instead, and every answer has a solo meaning when the add-on is not installed:

    team()      the add-on module, or None (not installed, or not this CLI's version)
    me()        who is acting: the team handle, or this machine's user
    sync()      the add-on's record sync while logged in to a team, or None (records stay on this machine)
    backend()   the backend for saved team credentials; without the add-on, solo, with one note
    register()  the `team`, `login` and `logout` commands: the add-on's, or ones that say how to get Team

`sniffdog team install` (``addon_install``) puts the add-on in ``~/.sniffdog/addons/<version>/``, outside the CLI's own
environment, so updating the CLI never removes it; a CLI of another version then asks for a matching add-on.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import click
import typer
from typer.core import TyperGroup

from . import __version__

NO_TEAM = "team features need Sniffdog Team: run `sniffdog team install` (https://sniffdog.dev/pricing)"

_loaded: list[ModuleType | None] = []  # one look per process
_said: set[str] = set()


def addons_root() -> Path:
    from .backends import HOME

    return Path(HOME) / "addons"


def _say(text: str) -> None:
    """A note on stderr, once per process, so `--json` output stays clean."""
    if text in _said:
        return
    _said.add(text)
    print(text, file=sys.stderr)


def team() -> ModuleType | None:
    """The installed add-on matching this CLI, or None."""
    if _loaded:
        return _loaded[0]
    here = addons_root() / __version__
    if here.is_dir() and str(here) not in sys.path:
        sys.path.insert(0, str(here))
    try:
        import sniffdog_team as mod  # type: ignore[import-not-found]
    except ImportError:
        mod = None
    if mod is not None and getattr(mod, "__version__", None) != __version__:
        _say(f"Sniffdog Team {getattr(mod, '__version__', '?')} does not match this Sniffdog {__version__}: "
             "run `sniffdog team install`")
        mod = None
    if mod is None and not here.is_dir():
        others = sorted(p.name for p in addons_root().glob("*") if p.is_dir() and not p.name.startswith("."))
        if others:  # updated the CLI, not the add-on
            _say(f"Sniffdog Team is installed for {others[-1]}, not this Sniffdog {__version__}: run "
                 "`sniffdog team install` (until then your team work waits on this machine)")
    _loaded.append(mod)
    return mod


def _logged_in() -> bool:
    from .backends import load_credentials

    return load_credentials() is not None


def me() -> str:
    t = team()
    if t is not None:
        return t.me()
    from .backends import load_credentials, local_identity

    creds = load_credentials()  # a team login while the add-on is missing: keep the team handle on entries
    return (creds or {}).get("handle") or local_identity()


def sync() -> ModuleType | None:
    """The add-on's sync module while logged in to a team; None when solo (or the add-on is missing)."""
    t = team()
    return t.sync() if t is not None else None


def active() -> bool:
    return sync() is not None


def backend(creds: dict) -> Any:
    """The backend for saved team credentials."""
    from .backends import LocalBackend

    t = team()
    if t is not None:
        return t.backend(creds)
    if not _said:
        _say("saved team login not used: Sniffdog Team is not installed (`sniffdog team install`); working on "
             "this machine, and your history waits to be sent")
    return LocalBackend()


def flush() -> None:
    """Send records that waited for the team server (a no-op when solo)."""
    s = sync()
    if s is not None:
        s.flush_outbox()
        refresh = getattr(s, "refresh_policy", None)  # the guard's copy of the team's policy (throttled)
        if refresh is not None:
            refresh()


def waiting() -> int:
    s = sync()
    return s.waiting() if s is not None else 0


def locked_text(record: dict, befores: list) -> str | None:
    """Why a `try` change cannot be undone here (its snapshot is sealed with a team key this machine lacks), or None."""
    t = team()
    if t is not None:
        return t.locked_text(record, befores)
    if record.get("locked") or any(isinstance(b, dict) and set(b) == {"sealed"} for b in befores):
        return "this change's snapshot is encrypted with a team key: " + NO_TEAM
    return None


def need() -> ModuleType:
    """The add-on, or a CLIError saying how to get it."""
    from .backends import CLIError

    t = team()
    if t is None:
        raise CLIError(NO_TEAM)
    return t


class _TeamGroup(TyperGroup):
    """`sniffdog team <anything>` without the add-on: say how to get Team instead of 'no such command'."""

    def resolve_command(self, ctx: click.Context, args: list[str]):
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError:
            if team() is None:
                click.echo(NO_TEAM, err=True)
                ctx.exit(1)
            raise


def register(app: typer.Typer) -> None:
    """Add the `team` group (with `install` always), and the add-on's commands or stand-ins that say how to get it."""
    from .addon_install import install_cmd

    team_app = typer.Typer(cls=_TeamGroup, help="Sniffdog Team: share fixes, history and approvals with your team.",
                           no_args_is_help=True)
    team_app.command("install")(install_cmd)
    t = team()
    if t is not None:
        t.register(app, team_app)
    else:
        def _stand_in() -> None:
            click.echo(NO_TEAM, err=True)
            raise typer.Exit(1)

        for name, text in (("login", "Join a team (needs Sniffdog Team)."),
                           ("logout", "Leave a team (needs Sniffdog Team)."),
                           ("room", "Incident rooms for people and agents (needs Sniffdog Team).")):
            app.command(name, help=text, rich_help_panel="Team",
                        context_settings={"allow_extra_args": True, "ignore_unknown_options": True})(_stand_in)
    app.add_typer(team_app, name="team", rich_help_panel="Team")
