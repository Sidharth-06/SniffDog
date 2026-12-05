"""Two-way Slack: the brief and every change land in a channel, with buttons that act.

Slack's Socket Mode carries button clicks over a connection Sniffdog opens, so nothing needs a public URL: the
buttons work while `sniffdog brief --live` runs somewhere (a laptop, a tmux session, a small VM).

* Keep / Undo on a change with an undo timer. Undo works for anyone in the channel: putting things back is always
  allowed. Keep is a person's decision; with approvers set, only they may.
* Approve test / Reject on a fix waiting for a person (the referee's live-traffic test).
* Close on an open sandbox.

Every click is recorded in the journal with who clicked it, and the message is updated to say what happened.
Tokens live in the OS keychain (`sniffdog setup --slack`); the channel and approvers in HOME/slack.json.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable

BOT, APP = "slack_bot", "slack_app"  # keychain entries

MANIFEST = {
    "display_information": {"name": "Sniffdog", "description": "What broke, what changed, and safe buttons to act"},
    "features": {"bot_user": {"display_name": "sniffdog", "always_online": False}},
    "oauth_config": {"scopes": {"bot": ["chat:write", "chat:write.public"]}},
    "settings": {"interactivity": {"is_enabled": True}, "socket_mode_enabled": True,
                 "org_deploy_enabled": False, "token_rotation_enabled": False},
}


# ── settings ─────────────────────────────────────────────────────────────────

def _path() -> Path:
    from .backends import HOME

    return Path(HOME) / "slack.json"


def settings() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(channel: str, approvers: list[str]) -> None:
    _path().parent.mkdir(parents=True, exist_ok=True)
    _path().write_text(json.dumps({"channel": channel, "approvers": approvers}, indent=1), encoding="utf-8")


def tokens() -> tuple[str | None, str | None]:
    from .llm import KeyStore

    store = KeyStore()
    return store.get(BOT), store.get(APP)


def configured() -> bool:
    bot, _ = tokens()
    return bool(bot and settings().get("channel"))


def client():
    from slack_sdk import WebClient

    bot, _ = tokens()
    return WebClient(token=bot, timeout=15)


# ── messages ─────────────────────────────────────────────────────────────────

def _esc(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}


def _buttons(*items: tuple[str, str, str | None]) -> dict:
    """(label, action_id, style: primary | danger | None)."""
    out = []
    for label, action, style in items:
        b = {"type": "button", "text": {"type": "plain_text", "text": label}, "action_id": action, "value": action}
        if style:
            b["style"] = style
        out.append(b)
    return {"type": "actions", "elements": out}


def timer_blocks(t: dict) -> list[dict]:
    """A change on an undo timer, with Keep and Undo."""
    from backend.harness.undo import clock_left

    what = "; ".join(f"{c['name']}: {', '.join(c['words'])}" for c in t["changes"])
    left = f"{clock_left(t['left'])} left" if t["left"] > 0 else "past its deadline"
    return [_section(f":hourglass_flowing_sand: *On an undo timer* `{t['id']}` in {_esc(t.get('namespace') or '')}\n"
                     f"{_esc(what)}  _{left}_"),
            _buttons(("Keep", f"try_keep:{t['id']}", "primary"), ("Undo now", f"try_undo:{t['id']}", "danger"))]


def brief_blocks(b: dict, timers: list[dict], context: str, now: float, with_logs: bool = False) -> tuple[str, list]:
    """The brief as one message: what is open first (with buttons), then what died and what is coming."""
    from .brief_cli import heading_line, headline, slack_payload

    text = headline(b, context)
    blocks: list[dict] = [_section(f"*{_esc(text)}*")]
    for t in timers[:5]:
        blocks += timer_blocks(t)
    from .reports import open_sandboxes, waiting_approval

    for f in waiting_approval()[:3]:
        sid = f.get("submission_id") or f.get("contract_id") or f.get("id")
        if not sid:
            continue
        blocks += [_section(f":raised_hand: *Waiting for a person:* `{_esc(sid)}` "
                            f"{_esc(f.get('summary') or f.get('fix_class') or '')}"),
                   _buttons(("Approve test", f"referee_approve:{sid}", "primary"),
                            ("Reject", f"referee_reject:{sid}", "danger"))]
    for s in open_sandboxes(now)[:3]:
        src = s.get("source") or {}
        blocks += [_section(f":test_tube: *Sandbox open* `{s['id']}`: a copy of {src.get('namespace')}/"
                            f"{src.get('deployment')}"),
                   _buttons(("Close it", f"sandbox_down:{s['id']}", None))]
    for h in (b.get("heading") or [])[:3]:
        blocks.append(_section(f":warning: *{_esc(h['ref'])}* {_esc(heading_line(h, now))}\nnext: `{_esc(h['next_step'])}`"))
    rest = slack_payload(b, context, now, with_logs=with_logs)["blocks"][1:]
    s = b.get("savings") or {}
    if s.get("items"):
        from backend.harness.pricing import usd

        rest.append({"type": "context", "elements": [{"type": "mrkdwn", "text": _esc(
            f"could save about {usd(s['total'])} a month across {s['count']} workloads ({s['basis']})")[:2900]}]})
    return text, (blocks + rest)[:50]


def post(text: str, blocks: list[dict], channel: str | None = None) -> tuple[bool, str]:
    try:
        r = client().chat_postMessage(channel=channel or settings().get("channel"), text=text[:3000], blocks=blocks)
        return True, r.get("ts", "")
    except Exception as exc:  # noqa: BLE001
        return False, str(getattr(exc, "response", {}).get("error", "") if hasattr(exc, "response") else exc)[:160]


def post_change(record: dict) -> None:
    """`try` armed a change: say so in the channel, with Keep and Undo (best effort, never fails the command)."""
    if not configured():
        return
    t = {"id": record["id"], "namespace": record["namespace"], "left": record["deadline"] - time.time(),
         "changes": [{"name": c["name"], "words": c.get("words") or []} for c in record.get("changes") or []]}
    post(f"change on an undo timer: {record['id']}", timer_blocks(t))


# ── buttons ──────────────────────────────────────────────────────────────────

def allowed(action: str, user: str) -> bool:
    """Undo and Close: anyone. Keep and the referee: a person, and only the named approvers when there are any."""
    if action in ("try_undo", "sandbox_down"):
        return True
    approvers = settings().get("approvers") or []
    return not approvers or user in approvers


def act(action: str, ref: str, user_id: str, user_name: str) -> str:
    """Carry out one button; returns what to say in the channel."""
    from backend.harness import journal

    if not allowed(action, user_id):
        return f"<@{user_id}> may not do that here (only the approvers set in `sniffdog setup --slack` may)."
    by = f"{user_name or user_id} in Slack"
    if action in ("try_keep", "try_undo"):
        from backend.harness import undo as U

        from . import try_cli

        rec = U.load(ref)
        if rec is None or rec.get("status") != U.ARMED:
            return f"`{ref}` is not on an undo timer any more ({(rec or {}).get('status', 'unknown')})."
        clients = try_cli.CLIENTS(rec.get("context") or None)
        if action == "try_keep":
            U.disarm(clients, rec["namespace"], rec["id"])
            try_cli._finish(rec, U.KEPT, f"kept by {by}")
            return f":white_check_mark: `{ref}` kept by <@{user_id}>. The undo timer is removed."
        changes = [U.Change.from_dict(c) for c in rec.get("changes") or []]
        ok, lines = try_cli.undo_all(rec, changes, clients)
        rec["reverted"] = ok
        try_cli._finish(rec, U.UNDONE if ok else U.FAILED, f"undone by {by}" if ok else "; ".join(lines))
        return (f":leftwards_arrow_with_hook: `{ref}` undone by <@{user_id}>: " + "; ".join(lines)) if ok else \
            f":x: `{ref}` could not be fully undone: " + "; ".join(lines)
    if action in ("referee_approve", "referee_reject"):
        from .backends import get_backend

        b = get_backend()
        if action == "referee_reject":
            b.referee_reject(ref, f"rejected by {by}")
            journal.write("referee.reject", f"rejected by {by}", ref=ref)
            return f":no_entry: `{ref}` rejected by <@{user_id}>."
        journal.write("referee.approve", f"test approved by {by}", ref=ref)
        result = b.referee_approve(ref)  # runs the live-traffic test: minutes
        view = b.referee_view(ref)
        return (f":test_tube: `{ref}` approved by <@{user_id}> and tested: *{view.get('words', '?')}*. "
                f"{view.get('sentence', '')}"[:2900]) if view else f"`{ref}` approved by <@{user_id}>: {result}"
    if action == "sandbox_down":
        from backend.harness import sandboxes as S

        from . import sandbox_cli

        rec = S.load(ref)
        if rec is None:
            return f"`{ref}` is already closed."
        sandbox_cli.teardown(rec)
        return f":broom: sandbox `{ref}` closed by <@{user_id}>."
    return f"unknown button {action}"


class Listener:
    """Socket Mode: button clicks arrive over a connection this process opens; each is acted on in its own thread."""

    def __init__(self, on_note: Callable[[str], None] | None = None) -> None:
        self.on_note = on_note or (lambda m: None)
        self.client = None

    def start(self) -> bool:
        bot, app = tokens()
        if not (bot and app):
            return False
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse

        self.client = SocketModeClient(app_token=app, web_client=client())

        def handle(c, req) -> None:
            c.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
            if req.type != "interactive" or (req.payload or {}).get("type") != "block_actions":
                return
            p = req.payload
            for a in p.get("actions") or []:
                action, _, ref = (a.get("action_id") or "").partition(":")
                user = p.get("user") or {}
                threading.Thread(target=self._run, args=(c, p, action, ref, user), daemon=True).start()

        self.client.socket_mode_request_listeners.append(handle)
        self.client.connect()
        return True

    def _run(self, c, payload: dict, action: str, ref: str, user: dict) -> None:
        try:
            reply = act(action, ref, user.get("id", ""), user.get("username") or user.get("name") or "")
        except Exception as exc:  # noqa: BLE001 - a failed action is said in the channel, never crashes the recorder
            reply = f":x: `{ref}`: {type(exc).__name__}: {str(exc).splitlines()[0][:200] if str(exc) else ''}"
        self.on_note(reply)
        ch = (payload.get("channel") or {}).get("id")
        msg = payload.get("message") or {}
        try:
            blocks = [b for b in msg.get("blocks") or [] if not any(
                (e.get("action_id") or "").endswith(f":{ref}") for e in b.get("elements") or [] if isinstance(e, dict))]
            blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": reply[:2900]}]})
            c.web_client.chat_update(channel=ch, ts=msg.get("ts"), text=msg.get("text") or reply, blocks=blocks)
        except Exception:  # noqa: BLE001 - the message may be gone; still reply in the channel
            try:
                c.web_client.chat_postMessage(channel=ch, text=reply)
            except Exception:  # noqa: BLE001
                pass

    def stop(self) -> None:
        if self.client is not None:
            try:
                self.client.close()
            except Exception:  # noqa: BLE001
                pass
