"""The team workspace on top of fix memory: who did what, who should look, and the receipts.

Single users get it in-process with no setup. A team points every CLI at one Sniffdog server,
whose workspace is then the shared fix tracker, the inbox, and the receipt ledger.

Fixes move through ``proposed -> awaiting_approval -> running -> confirmed | refuted | aborted |
inconclusive | rejected | ...`` (see ``receipts.lifecycle``). People can share a fix with a
teammate, comment (``@handle`` mentions land in that person's inbox), assign owners, and watch a
service to hear about approvals and verdicts on it. Visibility follows namespaces: a user limited
to some namespaces never sees fixes, receipts or inbox items for others.

Tables live in the fix-memory SQLite file, next to the attempts they describe.
"""

from __future__ import annotations

import json
import re
import secrets
import os
import time
import uuid
from dataclasses import dataclass
from typing import Callable

from . import receipts as rc
from .memory import FixMemory, StoredAttempt

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    handle TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    token_sha256 TEXT UNIQUE,
    token_expires_at REAL,
    namespaces TEXT,
    admin INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox (
    id TEXT PRIMARY KEY,
    recipient TEXT NOT NULL,
    kind TEXT NOT NULL,
    contract_id TEXT NOT NULL,
    sender TEXT,
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    read_at REAL
);
CREATE INDEX IF NOT EXISTS idx_inbox_recipient ON inbox(recipient, created_at);
CREATE TABLE IF NOT EXISTS comments (
    id TEXT PRIMARY KEY,
    contract_id TEXT NOT NULL,
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comments_contract ON comments(contract_id, created_at);
CREATE TABLE IF NOT EXISTS assignees (
    contract_id TEXT NOT NULL,
    handle TEXT NOT NULL,
    PRIMARY KEY (contract_id, handle)
);
CREATE TABLE IF NOT EXISTS watches (
    handle TEXT NOT NULL,
    service TEXT NOT NULL,
    PRIMARY KEY (handle, service)
);
CREATE TABLE IF NOT EXISTS receipts (
    seq INTEGER PRIMARY KEY,  -- assigned under the ledger lock: gapless, never reused
    contract_id TEXT NOT NULL UNIQUE,
    body TEXT NOT NULL,
    chain_sha256 TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS journal (
    uid TEXT PRIMARY KEY,     -- made by the writing CLI: a retried upload is never stored twice
    at REAL NOT NULL,
    author TEXT NOT NULL,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL DEFAULT '',
    namespace TEXT NOT NULL DEFAULT '',
    workload TEXT NOT NULL DEFAULT '',
    words TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}',
    context TEXT NOT NULL DEFAULT '',
    received_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_at ON journal(at);
CREATE TABLE IF NOT EXISTS shared_changes (
    id TEXT PRIMARY KEY,      -- a `sniffdog try` change id (ch_...)
    namespace TEXT NOT NULL,
    author TEXT NOT NULL,
    status TEXT NOT NULL,
    record TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    updated_by TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shared_changes_created ON shared_changes(created_at);
"""

JOURNAL_RETENTION_DAYS = 90
_EVENT_UID = re.compile(r"^[a-f0-9]{32}$")
_EVENT_KIND = re.compile(r"^[a-z_]{1,20}(\.[a-z_]{1,20}){0,2}$")
_CHANGE_ID = re.compile(r"^ch_[a-z0-9]{4,12}$")
_CHANGE_OPEN = "armed"

_HANDLE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,38}$")
_MENTION = re.compile(r"(?<![\w@])@([a-z0-9][a-z0-9._-]{0,38})")


class NotFound(KeyError):
    pass


class Forbidden(PermissionError):
    pass


@dataclass
class User:
    handle: str
    name: str = ""
    namespaces: list[str] | None = None  # None = every namespace
    admin: bool = False
    token_expires_at: float | None = None  # None = the token never expires
    kind: str = "person"  # "agent": an AI agent's submit-only key (never approves, reviews or manages users)

    def to_dict(self) -> dict:
        return {"handle": self.handle, "name": self.name, "namespaces": self.namespaces, "admin": self.admin,
                "token_expires_at": self.token_expires_at, "kind": self.kind}


def default_token_ttl_days() -> float | None:
    """Tokens expire after SNIFFDOG_TOKEN_TTL_DAYS (default 90); 0 means they never do."""
    try:
        days = float(os.getenv("SNIFFDOG_TOKEN_TTL_DAYS", "90"))
    except ValueError:
        days = 90.0
    return days if days > 0 else None


def normalize_handle(handle: str) -> str:
    h = handle.strip().lstrip("@").lower()
    if not _HANDLE.match(h):
        raise ValueError(f"invalid handle {handle!r}: use lowercase letters, digits, '.', '_' or '-'")
    return h


def change_keys(contract) -> list[str]:
    """What a fix changes, as comparable keys: ``app:image``, ``app:env:POOL_SIZE``, ``app:resources:limits.memory``.
    Two fixes that share a key changed the same thing (history and "already tried" compare them)."""
    keys: list[str] = []
    for a in contract.actions:
        p = getattr(a, "container_patch", None)
        if p is None:
            continue
        c = p.container
        if p.image:
            keys.append(f"{c}:image")
        keys += [f"{c}:env:{k}" for k in sorted(p.env)]
        for kind, values in sorted(p.resources.items()):
            keys += [f"{c}:resources:{kind}.{name}" for name in sorted(values)]
    return keys


def workload(contract) -> tuple[str | None, str | None]:
    for a in contract.actions:
        if a.kind.value != "notify":
            return a.namespace, a.target
    return None, None


class Workspace:
    def __init__(self, memory: FixMemory, *, clock: Callable[[], float] = time.time,
                 on_deliver: Callable[[dict], None] | None = None) -> None:
        self.memory = memory
        # same database (SQLite file or Postgres) and connection as the attempts: receipts never drift from them
        self._db, self._lock = memory._db, memory._lock
        self._clock = clock
        self.on_deliver = on_deliver  # e.g. forward inbox items to Slack/email webhooks
        with self._lock:
            self._db.executescript(_SCHEMA)
            try:  # workspaces created before token expiry existed
                self._db.execute("SELECT token_expires_at FROM users LIMIT 1")
            except Exception:
                self._db.execute("ALTER TABLE users ADD COLUMN token_expires_at REAL")
            for column, ddl in (("kind", "TEXT NOT NULL DEFAULT 'person'"), ("callback_secret", "TEXT")):
                try:  # workspaces created before agent principals existed
                    self._db.execute(f"SELECT {column} FROM users LIMIT 1")
                except Exception:
                    self._db.execute(f"ALTER TABLE users ADD COLUMN {column} {ddl}")

    # ── identities ───────────────────────────────────────────────────────

    def add_user(self, handle: str, name: str = "", *, namespaces: list[str] | None = None,
                 admin: bool = False, with_token: bool = True, ttl_days: float | None = None) -> str | None:
        """Create a user. Returns their API token once (only its hash is stored). Tokens expire; see
        ``default_token_ttl_days`` (pass ``ttl_days`` to override for this user)."""
        h = normalize_handle(handle)
        token = f"sdg_{secrets.token_urlsafe(32)}" if with_token else None
        ttl = ttl_days if ttl_days is not None else default_token_ttl_days()
        expires = self._clock() + ttl * 86400 if (token and ttl) else None
        with self._lock:
            if self._db.execute("SELECT 1 FROM users WHERE handle=?", (h,)).fetchone():
                raise ValueError(f"user @{h} already exists")
            self._db.execute(
                "INSERT INTO users(handle, name, token_sha256, token_expires_at, namespaces, admin, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (h, name, rc.sha256(token.encode()) if token else None, expires,
                 json.dumps(sorted(namespaces)) if namespaces is not None else None, int(admin), self._clock()))
        return token

    def create_agent(self, name: str, namespaces: list[str] | None = None) -> tuple[User, str]:
        """An AI agent that may submit fixes for verification. Returns (agent, token); the token is shown once.
        The handle is ``agent:<name>``, so an agent can never pass for a person, or for another agent."""
        handle = f"agent:{normalize_handle(name)}"
        token = f"sdg_{secrets.token_urlsafe(32)}"
        ttl = default_token_ttl_days()
        with self._lock:
            if self._db.execute("SELECT 1 FROM users WHERE handle=?", (handle,)).fetchone():
                raise ValueError(f"agent {handle} already exists")
            self._db.execute(
                "INSERT INTO users(handle, name, token_sha256, token_expires_at, namespaces, admin, created_at, kind,"
                " callback_secret) VALUES (?,?,?,?,?,0,?, 'agent', ?)",
                (handle, name, rc.sha256(token.encode()), self._clock() + ttl * 86400 if ttl else None,
                 json.dumps(sorted(namespaces)) if namespaces is not None else None, self._clock(),
                 secrets.token_urlsafe(32)))
        return self.user(handle), token  # type: ignore[return-value]

    def agent_secret(self, handle: str) -> str:
        """The key an agent verifies Sniffdog's signed callbacks with."""
        with self._lock:
            row = self._db.execute("SELECT callback_secret FROM users WHERE handle=? AND kind='agent'",
                                   (handle,)).fetchone()
        if not row or not row["callback_secret"]:
            raise NotFound(f"no agent {handle}")
        return row["callback_secret"]

    def rotate_token(self, handle: str, *, ttl_days: float | None = None) -> str:
        """Issue a new token (the old one stops working at once)."""
        h = normalize_handle(handle)
        token = f"sdg_{secrets.token_urlsafe(32)}"
        ttl = ttl_days if ttl_days is not None else default_token_ttl_days()
        with self._lock:
            if not self._db.execute("SELECT 1 FROM users WHERE handle=?", (h,)).fetchone():
                raise NotFound(f"no user @{h}")
            self._db.execute("UPDATE users SET token_sha256=?, token_expires_at=? WHERE handle=?",
                             (rc.sha256(token.encode()), self._clock() + ttl * 86400 if ttl else None, h))
        return token

    def revoke_token(self, handle: str) -> None:
        h = normalize_handle(handle)
        with self._lock:
            self._db.execute("UPDATE users SET token_sha256=NULL, token_expires_at=NULL WHERE handle=?", (h,))

    def ensure_user(self, handle: str, name: str = "") -> User:
        """Local mode: the person at the keyboard exists without a token."""
        h = normalize_handle(handle)
        if self.user(h) is None:
            self.add_user(h, name, with_token=False)
        return self.user(h)  # type: ignore[return-value]

    def user(self, handle: str) -> User | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM users WHERE handle=?", (handle.lstrip("@").lower(),)).fetchone()
        return self._to_user(row) if row else None

    def user_for_token(self, token: str) -> User | None:
        if not token:
            return None
        with self._lock:
            row = self._db.execute("SELECT * FROM users WHERE token_sha256=?", (rc.sha256(token.encode()),)).fetchone()
        if row and row["token_expires_at"] is not None and row["token_expires_at"] <= self._clock():
            return None  # expired: rotate it
        return self._to_user(row) if row else None

    def users(self) -> list[User]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM users ORDER BY handle").fetchall()
        return [self._to_user(r) for r in rows]

    def roster(self) -> list[dict]:
        """For admins: everyone, their access, and whether their token still works (never the token)."""
        with self._lock:
            rows = self._db.execute("SELECT * FROM users ORDER BY kind, handle").fetchall()
        now = self._clock()
        return [{**self._to_user(r).to_dict(), "joined_at": r["created_at"],
                 "active": r["token_sha256"] is not None and (r["token_expires_at"] is None
                                                              or r["token_expires_at"] > now)} for r in rows]

    @staticmethod
    def _to_user(row) -> User:
        return User(row["handle"], row["name"], json.loads(row["namespaces"]) if row["namespaces"] else None,
                    bool(row["admin"]), row["token_expires_at"], row["kind"] or "person")

    # ── permissions ──────────────────────────────────────────────────────

    @staticmethod
    def can_see(user: User, contract) -> bool:
        if user.admin or user.namespaces is None:
            return True
        spaces = {a.namespace for a in contract.actions if a.kind.value != "notify"}
        return bool(spaces) and spaces <= set(user.namespaces)

    def attempt(self, viewer: User, contract_id: str) -> StoredAttempt:
        """The attempt if this viewer may see it; NotFound otherwise (existence is not leaked)."""
        return self._attempt(viewer, contract_id)

    def _attempt(self, viewer: User, contract_id: str) -> StoredAttempt:
        att = self.memory.get_attempt(contract_id)
        if att is None:
            raise NotFound(contract_id)
        if not self.can_see(viewer, att.contract):
            raise NotFound(contract_id)  # existence is not leaked across namespaces
        return att

    # ── the tracker ──────────────────────────────────────────────────────

    def _item(self, att: StoredAttempt) -> dict:
        c = att.contract
        ns, dep = workload(c)
        with self._lock:
            assignees = [r["handle"] for r in self._db.execute(
                "SELECT handle FROM assignees WHERE contract_id=? ORDER BY handle", (c.id,))]
            n_comments = self._db.execute("SELECT COUNT(*) n FROM comments WHERE contract_id=?", (c.id,)).fetchone()["n"]
        return {
            "id": c.id,
            "status": rc.lifecycle(att),
            "fix_class": c.fix_class,
            "workload": f"{ns}/{dep}" if dep else None,
            "incident_id": c.incident_id,
            "hypothesis": c.hypothesis,
            "changes": change_keys(c),
            "source": c.source,
            "approved_by": att.approved_by,
            "evidence": att.evidence.value if att.evidence else None,
            "outcome": att.outcome.value if att.outcome else None,
            "updated_at": att.finished_at or att.proposed_at,
            "assignees": assignees,
            "comments": n_comments,
            "pr": {k: (att.detail or {}).get("gitops", {}).get(k) for k in ("url", "state", "file", "note")}
            if (att.detail or {}).get("gitops") else None,
        }

    def fixes(self, viewer: User, *, status: str | None = None, by: str | None = None, since: float | None = None,
              service: str | None = None, limit: int = 50) -> list[dict]:
        by = by.lstrip("@").lower() if by else None
        out = []
        for att in self.memory.list_attempts(since=since, limit=limit * 5):
            if not self.can_see(viewer, att.contract):
                continue
            item = self._item(att)
            if status and item["status"] != status and not (status == "finished" and att.status == "finished"):
                continue
            if by and item["approved_by"] != by and by not in item["assignees"]:
                continue
            if service and not _service_match(service, item["workload"]):
                continue
            out.append(item)
            if len(out) >= limit:
                break
        return out

    def fix(self, viewer: User, contract_id: str) -> dict:
        att = self._attempt(viewer, contract_id)
        c = att.contract
        with self._lock:
            comments = [dict(r) for r in self._db.execute(
                "SELECT id, author, body, created_at FROM comments WHERE contract_id=? ORDER BY created_at", (c.id,))]
            shares = [dict(r) for r in self._db.execute(
                "SELECT sender, recipient, note, created_at, read_at FROM inbox WHERE contract_id=? AND kind='share'"
                " ORDER BY created_at", (c.id,))]
            issued = self._db.execute("SELECT seq FROM receipts WHERE contract_id=?", (c.id,)).fetchone()
        ns, dep = workload(c)
        return {
            **self._item(att),
            "contract": c.model_dump(mode="json"),
            "verdict": (att.detail or {}).get("detail"),
            "causal": (att.detail or {}).get("causal"),
            "awaiting_approval": (att.detail or {}).get("awaiting_approval"),
            "comments": comments,
            "shares": shares,
            "watchers": self.watchers(f"{ns}/{dep}") if dep else [],
            "receipt": {"issued": bool(issued), "seq": issued["seq"] if issued else None,
                        "final": att.status == "finished"},
        }

    # ── sharing, inbox, comments, assignment, watching ───────────────────

    def _deliver(self, recipient: str, kind: str, contract_id: str, sender: str | None, note: str = "") -> dict:
        item = {"id": "ib_" + uuid.uuid4().hex[:12], "recipient": recipient, "kind": kind,
                "contract_id": contract_id, "sender": sender, "note": note, "created_at": self._clock(),
                "read_at": None}
        with self._lock:
            self._db.execute(
                "INSERT INTO inbox(id, recipient, kind, contract_id, sender, note, created_at) VALUES (?,?,?,?,?,?,?)",
                (item["id"], recipient, kind, contract_id, sender, note, item["created_at"]))
        if self.on_deliver:
            try:
                self.on_deliver(item)
            except Exception:  # a broken webhook must never lose the inbox item
                pass
        return item

    def _recipient(self, handle: str, contract) -> User:
        user = self.user(handle)
        if user is None:
            raise NotFound(f"no user @{handle.lstrip('@')}")
        if not self.can_see(user, contract):
            raise Forbidden(f"@{user.handle} cannot see fixes in this namespace")
        return user

    def share(self, sender: User, contract_id: str, recipient: str, note: str = "") -> dict:
        att = self._attempt(sender, contract_id)
        to = self._recipient(recipient, att.contract)
        note, _ = rc.redact(note)
        return self._deliver(to.handle, "share", contract_id, sender.handle, note)

    def inbox(self, viewer: User, *, unread_only: bool = False, limit: int = 50) -> list[dict]:
        sql = "SELECT * FROM inbox WHERE recipient=?" + (" AND read_at IS NULL" if unread_only else "")
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY created_at DESC LIMIT ?", (viewer.handle, limit)).fetchall()
        out = []
        for r in rows:
            att = self.memory.get_attempt(r["contract_id"])
            if att is None or not self.can_see(viewer, att.contract):
                continue  # access may have been narrowed since it was delivered
            out.append({**dict(r), "fix": self._item(att)})
        return out

    def mark_read(self, viewer: User, item_id: str | None = None) -> int:
        """Mark one item (or, with no id, everything) as read."""
        sql, args = "UPDATE inbox SET read_at=? WHERE recipient=? AND read_at IS NULL", [self._clock(), viewer.handle]
        if item_id:
            sql += " AND id=?"
            args.append(item_id)
        with self._lock:
            n = self._db.execute(sql, args).rowcount
        return n

    def comment(self, author: User, contract_id: str, body: str) -> dict:
        att = self._attempt(author, contract_id)
        body, _ = rc.redact(body.strip())
        if not body:
            raise ValueError("empty comment")
        item = {"id": "cm_" + uuid.uuid4().hex[:12], "contract_id": contract_id, "author": author.handle,
                "body": body, "created_at": self._clock()}
        with self._lock:
            self._db.execute("INSERT INTO comments(id, contract_id, author, body, created_at) VALUES (?,?,?,?,?)",
                             (item["id"], contract_id, author.handle, body, item["created_at"]))
        for handle in dict.fromkeys(_MENTION.findall(body.lower())):
            user = self.user(handle)
            if user and user.handle != author.handle and self.can_see(user, att.contract):
                self._deliver(user.handle, "mention", contract_id, author.handle, body[:280])
        return item

    def assign(self, by: User, contract_id: str, handle: str) -> dict:
        att = self._attempt(by, contract_id)
        to = self._recipient(handle, att.contract)
        with self._lock:
            added = self._db.execute("INSERT INTO assignees(contract_id, handle) VALUES (?,?) ON CONFLICT DO NOTHING",
                                     (contract_id, to.handle)).rowcount == 1
        if added and to.handle != by.handle:  # re-assigning the same owner is not news
            self._deliver(to.handle, "assigned", contract_id, by.handle, f"assigned by @{by.handle}")
        return self._item(att)

    def watch(self, user: User, service: str) -> list[str]:
        service = service.strip().lower()
        with self._lock:
            self._db.execute("INSERT INTO watches(handle, service) VALUES (?,?) ON CONFLICT DO NOTHING", (user.handle, service))
        return self.watching(user)

    def unwatch(self, user: User, service: str) -> list[str]:
        with self._lock:
            self._db.execute("DELETE FROM watches WHERE handle=? AND service=?", (user.handle, service.strip().lower()))
        return self.watching(user)

    def watching(self, user: User) -> list[str]:
        with self._lock:
            return [r["service"] for r in self._db.execute(
                "SELECT service FROM watches WHERE handle=? ORDER BY service", (user.handle,))]

    def watchers(self, workload_name: str) -> list[str]:
        with self._lock:
            rows = self._db.execute("SELECT handle, service FROM watches").fetchall()
        return sorted({r["handle"] for r in rows if _service_match(r["service"], workload_name)})

    # ── harness events: receipts and notifications ───────────────────────

    def on_harness_event(self, event: dict) -> None:
        """Subscribe to FixHarness events: issue receipts on verdicts and tell the people involved."""
        kind = event.get("type")
        meta = event.get("metadata") or {}
        contract_id = meta.get("contract_id")
        if kind not in ("verdict", "awaiting_approval") or not contract_id:
            return
        att = self.memory.get_attempt(contract_id)
        if att is None:
            return
        if kind == "verdict" and att.status == "finished":
            self.issue_receipt(contract_id)
        ns, dep = workload(att.contract)
        with self._lock:
            assignees = [r["handle"] for r in self._db.execute(
                "SELECT handle FROM assignees WHERE contract_id=?", (contract_id,))]
        note, _ = rc.redact(event.get("content", ""))
        for handle in dict.fromkeys([*self.watchers(f"{ns}/{dep}"), *assignees]):
            user = self.user(handle)
            if user and self.can_see(user, att.contract):
                self._deliver(handle, "approval_needed" if kind == "awaiting_approval" else "verdict",
                              contract_id, None, note[:500])

    # ── the team's journal: everyone's try, tune and sandbox, as one story ──

    @staticmethod
    def can_see_namespace(user: User, namespace: str) -> bool:
        """Entries with no namespace (a referee click, say) are for people who see every namespace."""
        if user.admin or user.namespaces is None:
            return True
        return bool(namespace) and namespace in user.namespaces

    def add_events(self, author: User, events: list[dict]) -> dict:
        """Store journal entries a CLI wrote. Idempotent by uid, so a retried upload is never doubled. Entries for
        a namespace the author cannot see are refused (and named, so the CLI stops retrying them)."""
        now, stored, refused = self._clock(), 0, []
        with self._lock:
            for e in events[:500]:
                uid = str(e.get("uid") or "")
                ns, kind = str(e.get("namespace") or "")[:253], str(e.get("kind") or "")
                if not _EVENT_UID.match(uid) or not _EVENT_KIND.match(kind) or not self.can_see_namespace(author, ns):
                    refused.append(uid or "?")
                    continue
                try:
                    at = min(float(e.get("at") or now), now + 300)  # a clock a little ahead is fine; the future is not
                except (TypeError, ValueError):
                    refused.append(uid)
                    continue
                words, _ = rc.redact(str(e.get("words") or "")[:500])
                detail = e.get("detail") if isinstance(e.get("detail"), dict) else {}
                stored += self._db.execute(
                    "INSERT INTO journal(uid, at, author, kind, ref, namespace, workload, words, detail, context,"
                    " received_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                    (uid, at, author.handle, kind, str(e.get("ref") or "")[:80], ns,
                     str(e.get("workload") or "")[:253], words, json.dumps(detail, default=str)[:4000],
                     str(e.get("context") or "")[:200], now)).rowcount or 0
            self._db.execute("DELETE FROM journal WHERE at < ?", (now - JOURNAL_RETENTION_DAYS * 86400,))
        return {"stored": stored, "refused": refused}

    def events(self, viewer: User, since: float, until: float | None = None, *, namespace: str | None = None,
               workload: str | None = None, limit: int = 2000) -> list[dict]:
        sql, args = "SELECT * FROM journal WHERE at >= ?", [since]
        for col, val in (("namespace", namespace), ("workload", workload)):
            if val:
                sql += f" AND {col} = ?"
                args.append(val)
        if until is not None:
            sql += " AND at <= ?"
            args.append(until)
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY at LIMIT ?", (*args, min(limit, 5000))).fetchall()
        out = []
        for r in rows:
            if not self.can_see_namespace(viewer, r["namespace"]):
                continue
            item = dict(r)
            item["by"] = item.pop("author")
            item.pop("received_at", None)
            try:
                item["detail"] = json.loads(item["detail"] or "{}")
            except ValueError:
                item["detail"] = {}
            out.append(item)
        return out

    # ── `sniffdog try` changes: any teammate can see, keep or undo one ──────

    def put_change(self, author: User, record: dict) -> dict:
        """Store the record of a change on an undo timer. The first writer stays its author; a finished change is
        never re-opened by a late copy from another machine."""
        cid, ns = str(record.get("id") or ""), str(record.get("namespace") or "")
        if not _CHANGE_ID.match(cid):
            raise ValueError(f"'{cid}' is not a change id")
        if not ns or not self.can_see_namespace(author, ns):
            raise Forbidden(f"@{author.handle} cannot see namespace {ns or '?'}")
        status, now = str(record.get("status") or _CHANGE_OPEN)[:20], self._clock()
        body = json.dumps(record, default=str)
        if len(body) > 2_000_000:
            raise ValueError("that change record is too large to share")
        with self._db.transaction():
            row = self._db.execute("SELECT namespace, status FROM shared_changes WHERE id=?" + self._db.for_update,
                                   (cid,)).fetchone()
            if row is None:
                self._db.execute("INSERT INTO shared_changes(id, namespace, author, status, record, created_at,"
                                 " updated_at, updated_by) VALUES (?,?,?,?,?,?,?,?)",
                                 (cid, ns, str(record.get("by") or author.handle)[:39], status, body,
                                  float(record.get("created") or now), now, author.handle))
            elif row["namespace"] != ns:
                raise Forbidden(f"{cid} belongs to another namespace")
            elif row["status"] == _CHANGE_OPEN or status != _CHANGE_OPEN:
                self._db.execute("UPDATE shared_changes SET status=?, record=?, updated_at=?, updated_by=? WHERE id=?",
                                 (status, body, now, author.handle, cid))
        return self.change(author, cid)

    def change(self, viewer: User, change_id: str) -> dict:
        with self._lock:
            row = self._db.execute("SELECT * FROM shared_changes WHERE id=?", (change_id,)).fetchone()
        if row is None or not self.can_see_namespace(viewer, row["namespace"]):
            raise NotFound(change_id)  # existence is not leaked across namespaces
        return self._change(row)

    def changes(self, viewer: User, *, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM shared_changes ORDER BY created_at DESC LIMIT ?",
                                    (min(limit, 500) * 4,)).fetchall()
        return [self._change(r) for r in rows if self.can_see_namespace(viewer, r["namespace"])][:limit]

    @staticmethod
    def _change(row) -> dict:
        record = json.loads(row["record"])
        return {**record, "by": row["author"], "updated_by": row["updated_by"], "updated_at": row["updated_at"]}

    # ── receipts ─────────────────────────────────────────────────────────

    def _body(self, att: StoredAttempt) -> dict:
        return rc.build(att, self.memory.get_prediction(att.contract.incident_id),
                        self.memory.class_stats(att.contract.fix_class), generated_at=self._clock())

    def receipt(self, viewer: User, contract_id: str) -> dict:
        """The issued receipt, or a draft for a fix that has no verdict yet.

        A finished fix is sealed at its verdict or on first request, whichever comes first (a verdict
        may have been recorded by another process while no workspace was listening).
        """
        att = self._attempt(viewer, contract_id)
        if att.status == "finished":
            return self.issue_receipt(contract_id)
        return self._body(att)

    def issue_receipt(self, contract_id: str) -> dict:
        """Seal and append to the ledger (idempotent). Only finished attempts get receipts."""
        att = self.memory.get_attempt(contract_id)
        if att is None or att.status != "finished":
            raise ValueError(f"{contract_id} has no verdict yet; only finished fixes are issued receipts")
        # One writer at a time across every process and server: two cannot both append receipt #N.
        with self._db.transaction(advisory_lock="sniffdog-receipt-ledger"):
            row = self._db.execute("SELECT body FROM receipts WHERE contract_id=?", (contract_id,)).fetchone()
            if row:
                return json.loads(row["body"])
            last = self._db.execute("SELECT seq, chain_sha256 FROM receipts ORDER BY seq DESC LIMIT 1").fetchone()
            seq = (last["seq"] + 1) if last else 1
            sealed = rc.seal(self._body(att), seq=seq, prev_chain=last["chain_sha256"] if last else rc.GENESIS)
            self._db.execute("INSERT INTO receipts(seq, contract_id, body, chain_sha256, created_at) VALUES (?,?,?,?,?)",
                             (seq, contract_id, json.dumps(sealed, ensure_ascii=False, default=str),
                              sealed["integrity"]["chain_sha256"], self._clock()))
        return sealed

    def verify_ledger(self, *, key: str | None = None) -> dict:
        """Recompute the whole chain: any edited, reordered or deleted receipt shows up here."""
        problems: list[str] = []
        prev = rc.GENESIS
        with self._lock:
            rows = self._db.execute("SELECT seq, contract_id, body, chain_sha256 FROM receipts ORDER BY seq").fetchall()
        for expected_seq, row in enumerate(rows, start=1):
            r = json.loads(row["body"])
            integ = r.get("integrity") or {}
            if row["seq"] != expected_seq or integ.get("seq") != expected_seq:
                problems.append(f"#{row['seq']} ({row['contract_id']}): gap or reorder in the ledger")
            if integ.get("prev_chain_sha256") != prev:
                problems.append(f"#{row['seq']} ({row['contract_id']}): does not follow the previous receipt")
            problems += [f"#{row['seq']} ({row['contract_id']}): {p}" for p in rc.verify(r, key=key)]
            if row["chain_sha256"] != integ.get("chain_sha256"):
                problems.append(f"#{row['seq']} ({row['contract_id']}): ledger index disagrees with the receipt")
            prev = integ.get("chain_sha256", prev)
        return {"receipts": len(rows), "head": prev, "ok": not problems, "problems": problems}


def _service_match(pattern: str, workload_name: str | None) -> bool:
    """'checkout-api', 'shop/checkout-api' and 'shop/*' all match shop/checkout-api."""
    if not workload_name:
        return False
    pattern = pattern.strip().lower()
    ns, _, dep = workload_name.partition("/")
    if "/" not in pattern:
        return pattern == dep
    pns, _, pdep = pattern.partition("/")
    return pns == ns and pdep in ("*", dep)
