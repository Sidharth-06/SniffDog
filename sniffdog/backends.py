"""Where the CLI's workspace lives: in this process, on this machine.

With Sniffdog Team (the add-on, see ``addons``) a team backend extends this one: everything still runs here, and
records are shared with the team.
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import hashlib
import itertools
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable

import httpx

HOME = Path(os.getenv("SNIFFDOG_HOME", Path.home() / ".sniffdog"))
CREDENTIALS = HOME / "credentials.json"

# ── tests in flight ─────────────────────────────────────────────────────────
# While a process runs a test it keeps a marker file fresh. That lets the next `sniffdog` command tell a test
# that is still running somewhere from one whose process died mid-test, which it then cleans up
# (LocalBackend.recover_interrupted): test copies removed, an applied change rolled back.

BEAT_SECONDS, STALE_SECONDS = 10.0, 45.0
_marker_ids = itertools.count()


def _marker_prefix(memory_path: str) -> str:
    return hashlib.sha256(str(memory_path).encode("utf-8")).hexdigest()[:12]


@contextlib.contextmanager
def test_in_flight(memory_path: str):
    """Hold a fresh marker for as long as this process is running a test against ``memory_path``."""
    path = HOME / "running" / f"{_marker_prefix(memory_path)}-{os.getpid()}-{next(_marker_ids)}.beat"
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(BEAT_SECONDS):
            try:
                path.touch()
            except OSError:
                pass

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError:
        pass
    threading.Thread(target=beat, name="sniffdog-test-beat", daemon=True).start()
    try:
        yield
    finally:
        stop.set()
        try:
            path.unlink()
        except OSError:
            pass


def someone_is_testing(memory_path: str) -> bool:
    """Is any process running a test against this fix memory right now? Markers left by dead processes are removed."""
    alive, now = False, time.time()
    try:
        markers = list((HOME / "running").glob(f"{_marker_prefix(memory_path)}-*.beat"))
    except OSError:
        return False
    for marker in markers:
        try:
            if now - marker.stat().st_mtime < STALE_SECONDS:
                alive = True
            else:
                marker.unlink()
        except OSError:
            pass
    return alive


class CLIError(RuntimeError):
    """A failure to show the user as-is (no traceback)."""


def local_identity() -> str:
    raw = os.getenv("SNIFFDOG_USER") or getpass.getuser() or "me"
    handle = re.sub(r"[^a-z0-9._-]+", "-", raw.lower()).strip("-.") or "me"
    return handle[:39]


def _default_path(env: str, repo_relative: str, home_name: str) -> str:
    if os.getenv(env) or os.getenv("SNIFFDOG_DATABASE_URL"):
        from backend.harness.db import database_url

        return database_url(env, "")
    if Path(repo_relative).exists():  # inside a Sniffdog checkout: share the server's files
        return repo_relative
    return str(HOME / home_name)


def load_credentials() -> dict | None:
    if os.getenv("SNIFFDOG_SERVER_URL") and os.getenv("SNIFFDOG_TOKEN"):
        return {"server": os.environ["SNIFFDOG_SERVER_URL"], "token": os.environ["SNIFFDOG_TOKEN"]}
    try:
        return json.loads(CREDENTIALS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_credentials(server: str, token: str, *, handle: str | None = None) -> Path:
    HOME.mkdir(parents=True, exist_ok=True)
    data = {"server": server.rstrip("/"), "token": token, **({"handle": handle} if handle else {})}
    CREDENTIALS.write_text(json.dumps(data), encoding="utf-8")
    try:
        CREDENTIALS.chmod(0o600)
    except OSError:
        pass
    return CREDENTIALS


_VERDICT = {"confirmed": "proven", "refuted": "not_proven", "aborted": "made_worse", "inconclusive": "couldnt_tell"}


def _report_verdict(result, via: str) -> None:
    """Count a finished test (only its outcome, never what was changed or where)."""
    from . import telemetry

    outcome = str((result or {}).get("outcome") or (result or {}).get("status") or "") if isinstance(result, dict) else ""
    if outcome in _VERDICT or outcome in ("held", "blocked", "failed_to_apply", "rolled_back"):
        telemetry.event("verdict", outcome=_VERDICT.get(outcome, outcome), via=via,
                        evidence=str(result.get("evidence") or ""))


def get_backend() -> "LocalBackend":
    """Solo, or (with Sniffdog Team installed and a saved team login) the add-on's team backend."""
    creds = load_credentials()
    if creds:
        from . import addons

        return addons.backend(creds)
    return LocalBackend()


# ── local: the workspace in this process ─────────────────────────────────────

class LocalBackend:
    mode = "local"

    def __init__(self, memory_path: str | None = None, checkpoint_path: str | None = None,
                 handle: str | None = None) -> None:
        from backend.harness import FixMemory
        from backend.harness.collab import Workspace

        self.memory_path = memory_path or _default_path("SNIFFDOG_MEMORY_DB", "runs/fix_memory.sqlite3",
                                                        "memory.sqlite3")
        self.checkpoint_path = checkpoint_path or _default_path(
            "SNIFFDOG_CHECKPOINT_DB", "runs/harness_checkpoints.sqlite3", "checkpoints.sqlite3")
        self.memory = FixMemory(self.memory_path)
        self.ws = Workspace(self.memory)
        self.me = self.ws.ensure_user(handle or local_identity())
        self._harness = None

    def _wrap(self, fn, *args, **kwargs):
        from backend.harness.collab import Forbidden, NotFound

        try:
            return fn(*args, **kwargs)
        except NotFound as e:
            raise CLIError(f"not found: {str(e).strip(chr(39))}") from None
        except (Forbidden, ValueError) as e:
            raise CLIError(str(e)) from None

    def whoami(self) -> dict:
        return {**self.me.to_dict(), "mode": "local", "memory": self.memory_path,
                "watching": self.ws.watching(self.me)}

    def fixes(self, **filters) -> list[dict]:
        return self.ws.fixes(self.me, **filters)

    def fix(self, cid: str) -> dict:
        return self._wrap(self.ws.fix, self.me, cid)

    def receipt(self, cid: str) -> dict:
        return self._wrap(self.ws.receipt, self.me, cid)

    def share(self, cid: str, to: str, note: str) -> dict:
        self._wrap(self.ws.ensure_user, to)  # solo mode: teammates exist once named
        return self._wrap(self.ws.share, self.me, cid, to, note)

    def inbox(self, unread_only: bool) -> list[dict]:
        return self.ws.inbox(self.me, unread_only=unread_only)

    def mark_read(self, item_id: str | None = None) -> int:
        return self.ws.mark_read(self.me, item_id)

    def comment(self, cid: str, body: str) -> dict:
        return self._wrap(self.ws.comment, self.me, cid, body)

    def assign(self, cid: str, handle: str) -> dict:
        self._wrap(self.ws.ensure_user, handle)
        return self._wrap(self.ws.assign, self.me, cid, handle)

    def watch(self, service: str, on: bool = True) -> list[str]:
        return self.ws.watch(self.me, service) if on else self.ws.unwatch(self.me, service)

    def verify(self) -> dict:
        return self.ws.verify_ledger()

    def incidents(self, limit: int = 20) -> list[dict]:
        return self.memory.list_incidents(limit)

    def report_incident(self, namespace: str, deployment: str, failure_type: str, summary: str) -> str:
        """Record an incident the agent observed on the cluster (no Alertmanager needed) and return its id.

        It goes through the same translation an alert does, so the planner treats it identically."""
        import hashlib
        from datetime import datetime, timezone

        from backend.harness import alertmanager

        now = datetime.now(timezone.utc)
        fp = hashlib.sha1(f"{namespace}/{deployment}/{failure_type}".encode()).hexdigest()[:16]
        tr = alertmanager.translate({"alerts": [{
            "status": "firing", "fingerprint": fp, "startsAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "labels": {"alertname": f"Observed:{failure_type}", "sniffdog_failure_type": failure_type,
                       "namespace": namespace, "deployment": deployment, "severity": "warning"},
            "annotations": {"description": summary[:500]}}]})
        if not tr.incidents:
            raise CLIError(tr.skipped[0].reason if tr.skipped else "could not turn that into an incident")
        inc = tr.incidents[0]
        inc["source"] = "agent"
        self.memory.record_incident(inc)
        return inc["id"]

    def plan(self, incident_id: str) -> dict:
        prediction = self.memory.get_prediction(incident_id)
        if prediction is None:
            raise CLIError(f"no incident {incident_id}")
        return self._run(lambda h: h.plan(prediction), close=True).to_dict()

    def dry_run(self, cid: str) -> dict:
        self._wrap(self.ws.attempt, self.me, cid)
        self._need_cluster("nothing to dry-run against")
        return self._run(lambda h: h.execute(cid, dry_run_only=True), close=True).to_dict()

    # ── the referee: other agents' fixes, proven on a copy ───────────────

    def create_agent(self, name: str, namespaces: list[str] | None = None) -> dict:
        agent, token = self._wrap(self.ws.create_agent, name, namespaces)
        return {"handle": agent.handle, "token": token, "callback_secret": self.ws.agent_secret(agent.handle)}

    def ensure_agent(self, name: str) -> None:
        """Register a local agent if it isn't yet (the MCP server does this for the agent it was started for:
        installing the plugin is the connection). Agents can submit; only a person approves."""
        short = (name or "").removeprefix("agent:")
        if short and self.ws.user(f"agent:{short}") is None:
            self._wrap(self.ws.create_agent, short, None)

    def _referee(self, op):
        from backend.harness.referee import Locked, NotPromotable, Referee, Refused

        async def go(h):
            return await op(Referee(h, workspace=self.ws))

        try:
            return self._run(go)
        except (Locked, Refused, NotPromotable) as e:
            raise CLIError(str(e)) from None

    def referee_submit(self, payload: dict, agent: str | None = None) -> dict:
        from pydantic import ValidationError

        from backend.harness.referee import Submission

        name = (agent or "").removeprefix("agent:")
        who = self.ws.user(f"agent:{name}") if name else None
        if who is None or who.kind != "agent":
            raise CLIError(f"no agent '{name or '?'}' here yet: run `sniffdog referee connect {name or '<name>'}` first")
        try:
            sub = Submission.model_validate(payload)
        except ValidationError as e:
            raise CLIError(_validation_text(e)) from None
        self._need_cluster("nothing was submitted")
        result = self._referee(lambda r: r.submit(sub, who))
        from . import telemetry

        telemetry.event("fix_submitted", via="referee", blocked=result.get("status") == "blocked")
        return result

    def _referee_read(self, fn):
        """Verdicts and the scorecard are read from the fix memory: no cluster, model or graph needed."""
        from types import SimpleNamespace

        from backend.harness.referee import Referee, Refused

        try:
            return fn(Referee(SimpleNamespace(memory=self.memory), workspace=self.ws))
        except Refused as e:
            raise CLIError(str(e)) from None

    def referee_view(self, sid: str) -> dict:
        return self._referee_read(lambda r: r.view(sid))

    def referee_approve(self, sid: str) -> dict:
        result = self._referee(lambda r: r.approve(sid, self.me.handle))
        _report_verdict(result, via="referee")
        return result

    def referee_promote(self, sid: str) -> dict:
        return self._referee(lambda r: r.promote(sid, self.me.handle))

    def referee_reject(self, sid: str, reason: str) -> dict:
        return self._referee(lambda r: r.reject(sid, reason, self.me.handle))

    def referee_scorecard(self) -> dict:
        return self._referee_read(lambda r: r.scorecard())

    def gitops_sync(self) -> list[dict]:
        from backend.harness.gitops import GitOpsHook

        hooks = [hk for hk in self.harness().hooks if isinstance(hk, GitOpsHook)]
        if not hooks:
            raise CLIError("GitOps is not configured (add .sniffdog/gitops.yaml or set SNIFFDOG_GITOPS_CONFIG)")

        async def go(h):
            out = []
            for hook in hooks:
                out += await hook.sync()
            return out

        return self._run(go)

    def _run(self, fn, close: bool = True):
        h = self.harness()

        async def go():
            try:
                return await fn(h)
            finally:
                if close:
                    await h.aclose()

        try:
            with test_in_flight(self.memory_path):
                return asyncio.run(go())
        finally:
            if close:
                # the harness's checkpoint saver keeps asyncio locks bound to this call's event loop
                self._harness = None

    def recover_interrupted(self) -> list[dict]:
        """Clean up tests a previous process left unfinished (it crashed, was killed, or the machine went down).

        Test copies are removed and a change that was applied for a test is rolled back; the attempt is recorded
        as inconclusive. A test another process is still running is left alone. Each entry says whether the
        clean-up happened (``recovered``) and what was done.
        """
        ids = self.memory.running_attempts()
        if not ids or someone_is_testing(self.memory_path):
            return []
        h = self.harness()
        if h.executor is None:  # no cluster here: nothing can be removed or rolled back from this machine
            self._harness = None
            return [{"contract_id": cid, "recovered": False, "detail": "no cluster is connected"} for cid in ids]
        self._run(lambda harness: harness.recover_inflight())
        out = []
        for cid in ids:
            att = self.memory.get_attempt(cid)
            done = att is not None and att.status != "running"
            out.append({"contract_id": cid, "recovered": done,
                        "detail": str(((att.detail or {}) if att else {}).get("detail") or "")})
        return out

    def _need_cluster(self, consequence: str) -> None:
        """Stop with the real reason when a command needs the cluster and none is connected."""
        h = self.harness()
        if h.executor is not None:
            return
        status = getattr(h, "cluster", None)
        if status is not None and not status.ok:
            raise CLIError(f"{status.problem} {status.fix} ({consequence}; `sniffdog doctor` checks the connection)")
        raise CLIError(f"no executor: Sniffdog is plan-only here, so {consequence} (unset "
                       "SNIFFDOG_HARNESS_EXECUTOR to use the current kubeconfig, or set it to simulated for a demo)")

    # reviews run the canary right here, so the harness is only built when needed
    def harness(self):
        if self._harness is None:
            from backend.harness.local import build_local_harness

            self._harness = build_local_harness(self.memory, self.checkpoint_path)
            self._harness.subscribe(self.ws.on_harness_event)
        return self._harness

    def review(self, cid: str, *, approve: bool, reason: str = "",
               on_event: Callable[[dict], None] | None = None) -> dict:
        att = self._wrap(self.ws.attempt, self.me, cid)
        h = self.harness()
        if on_event:
            h.subscribe(on_event)

        async def go():
            try:
                pending = await h.pending_decision(cid)
                if approve:
                    self._need_cluster("the canary can't run")
                    if pending:
                        return (await h.decide(cid, approved_by=self.me.handle)).to_dict()
                    if att.status != "proposed":
                        raise CLIError(f"{cid} is already {att.status}")
                    return (await h.execute(cid, approved_by=self.me.handle)).to_dict()
                if not reason.strip():
                    raise CLIError("a reason is required to reject")
                if pending:
                    return (await h.decide(cid, reject_reason=reason, decided_by=self.me.handle)).to_dict()
                if att.status != "proposed":
                    raise CLIError(f"{cid} is already {att.status}")
                from backend.harness import Evidence, Outcome

                self.memory.record_outcome(cid, Outcome.REJECTED, Evidence.HUMAN,
                                           {"detail": f"rejected by {self.me.handle}: {reason}"})
                self.ws.issue_receipt(cid)
                return {"contract_id": cid, "outcome": "rejected"}
            finally:
                await h.aclose()

        try:
            with test_in_flight(self.memory_path) if approve else contextlib.nullcontext():
                result = asyncio.run(go())
        finally:
            self._harness = None  # see _run: its saver's locks belong to this loop
        if approve:
            _report_verdict(result, via="canary")
        return result


def _validation_text(e) -> str:
    """A pydantic error as one line a person can act on."""
    parts = []
    for err in e.errors():
        where = ".".join(str(x) for x in err["loc"])
        msg = str(err["msg"]).removeprefix("Value error, ")
        parts.append(f"{where}: {msg}" if where else msg)
    return "; ".join(parts)
