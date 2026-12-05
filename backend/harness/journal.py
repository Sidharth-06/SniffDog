"""The journal: one record of everything Sniffdog did, so its features can tell one story.

`try` writes when a change is armed, kept or undone; `tune` when it starts and when it names a winner; `sandbox`
when one opens, submits and closes. The brief reads it to say "it crashed 31 minutes after `sniffdog try` changed
env POOL_SIZE", and `sniffdog brief --timeline` shows a shift's story in order. It is kept on this machine
(``HOME/journal.sqlite3``), holds names and words, never env values or logs, and keeps 90 days.

On a team (`sniffdog login`), entries also go to the team server, and reads merge in what teammates did, each
entry carrying who did it (``by``). Entries written while solo stay on this machine. See ``sniffdog.addons``.

Writing never fails the command that writes: a journal that cannot be opened is skipped silently.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

RETENTION_DAYS = 90
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL,
  kind TEXT NOT NULL,          -- e.g. try.armed, try.kept, tune.result, sandbox.up
  ref TEXT NOT NULL DEFAULT '',-- the id a person can type: ch_ab3k9z, sbx-k3m9, a submission id
  namespace TEXT NOT NULL DEFAULT '',
  workload TEXT NOT NULL DEFAULT '',
  words TEXT NOT NULL DEFAULT '',  -- one sentence for a person
  detail TEXT NOT NULL DEFAULT '{}',
  context TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_at ON events(at);
CREATE INDEX IF NOT EXISTS events_workload ON events(namespace, workload, at);
"""
# added for teams; journals from before get them on first open
COLUMNS = (("uid", "TEXT"), ("author", "TEXT NOT NULL DEFAULT ''"),
           ("sync", "INTEGER NOT NULL DEFAULT -1"))  # -1 local only, 0 waiting for the server, 1 sent, 2 refused
LOCAL, WAITING, SENT, REFUSED = -1, 0, 1, 2
# what the last read() could include: {"team": logged in, "reached": the server answered}
last_read = {"team": False, "reached": False}


def path() -> Path:
    from sniffdog import backends

    return Path(backends.HOME) / "journal.sqlite3"


def _connect() -> sqlite3.Connection:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=3)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    have = {r["name"] for r in con.execute("PRAGMA table_info(events)")}
    for name, ddl in COLUMNS:
        if name not in have:
            con.execute(f"ALTER TABLE events ADD COLUMN {name} {ddl}")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS events_uid ON events(uid)")
    con.execute("CREATE INDEX IF NOT EXISTS events_sync ON events(sync)")
    return con


def _me() -> str:
    try:
        from sniffdog.addons import me

        return me()
    except Exception:  # noqa: BLE001 - the server package runs without the CLI
        return ""


def _team():
    try:
        from sniffdog import addons

        return addons.sync()
    except Exception:  # noqa: BLE001 - the server package runs without the CLI
        return None


def _logged_in() -> bool:
    """A saved team login, even while Sniffdog Team is missing (a CLI update): entries then wait to be sent."""
    try:
        from sniffdog.backends import load_credentials

        return load_credentials() is not None
    except Exception:  # noqa: BLE001 - the server package runs without the CLI
        return False


def write(kind: str, words: str, *, ref: str = "", namespace: str = "", workload: str = "", detail: dict | None = None,
          context: str = "", at: float | None = None) -> None:
    team = _team()
    try:
        with _lock:
            con = _connect()
            try:
                with con:
                    con.execute("INSERT INTO events (at, kind, ref, namespace, workload, words, detail, context, uid,"
                                " author, sync) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                [at or time.time(), kind, ref, namespace, workload, words[:500],
                                 json.dumps(detail or {}, default=str)[:4000], context, uuid.uuid4().hex, _me(),
                                 WAITING if team is not None or _logged_in() else LOCAL])
                    con.execute("DELETE FROM events WHERE at < ?", [time.time() - RETENTION_DAYS * 86400])
            finally:
                con.close()
    except Exception:  # noqa: BLE001 - the journal must never break the command that writes to it
        return
    if team:
        flush()


def flush(limit: int = 500) -> int:
    """Send entries waiting for the team server; how many it took (0 when solo, unreachable or nothing waits)."""
    team = _team()
    if team is None or not team.reachable():
        return 0
    try:
        with _lock:
            con = _connect()
            try:
                rows = [dict(r) for r in con.execute(
                    "SELECT uid, at, kind, ref, namespace, workload, words, detail, context FROM events "
                    "WHERE sync = ? ORDER BY at LIMIT ?", [WAITING, limit])]
            finally:
                con.close()
        if not rows:
            return 0
        for r in rows:
            try:
                r["detail"] = json.loads(r["detail"] or "{}")
            except ValueError:
                r["detail"] = {}
        result = team.push_events(rows)
        if result is None:
            return 0
        sent, refused = result
        with _lock:
            con = _connect()
            try:
                with con:
                    for uids, state in ((sent, SENT), (refused, REFUSED)):
                        con.executemany("UPDATE events SET sync = ? WHERE uid = ?", [(state, u) for u in uids])
            finally:
                con.close()
        return len(sent)
    except Exception:  # noqa: BLE001 - sending is best effort; the entries wait for next time
        return 0


def waiting() -> int:
    """Entries written on a team that have not reached the server yet."""
    if not path().is_file():
        return 0
    try:
        con = _connect()
        try:
            return con.execute("SELECT COUNT(*) FROM events WHERE sync = ?", [WAITING]).fetchone()[0]
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return 0


def read(since: float, until: float | None = None, *, namespace: str | None = None, workload: str | None = None,
         kinds: tuple[str, ...] | None = None) -> list[dict]:
    """Entries in a window, oldest first; on a team, teammates' too. Each has ``by``: who did it."""
    team = _team()
    rows = _read_local(since, until, namespace, workload)
    last_read.update(team=bool(team), reached=False)
    if team:
        flush()
        theirs = team.pull_events(since, until, namespace, workload)
        if theirs is not None:
            last_read["reached"] = True
            seen = {r.get("uid") for r in rows if r.get("uid")}
            rows += [{**r, "id": None} for r in theirs if r.get("uid") not in seen]
            rows.sort(key=lambda r: r["at"])
    return [r for r in rows if not kinds or any(r["kind"] == k or r["kind"].startswith(k + ".") for k in kinds)]


def _read_local(since: float, until: float | None, namespace: str | None, workload: str | None) -> list[dict]:
    if not path().is_file():
        return []
    here = _me()
    q, args = "SELECT * FROM events WHERE at >= ?", [since]
    if until is not None:
        q += " AND at <= ?"
        args.append(until)
    if namespace:
        q += " AND namespace = ?"
        args.append(namespace)
    if workload:
        q += " AND workload = ?"
        args.append(workload)
    q += " ORDER BY at"
    try:
        con = _connect()
        try:
            rows = [dict(r) for r in con.execute(q, args).fetchall()]
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for r in rows:
        try:
            r["detail"] = json.loads(r["detail"] or "{}")
        except ValueError:
            r["detail"] = {}
        r["by"] = r.pop("author", "") or here
        r.pop("sync", None)
        out.append(r)
    return out


def last_change_before(namespace: str, workload: str, before: float, window: float) -> dict | None:
    """The latest change Sniffdog made to the workload itself in the window before a moment (for the brief).
    Tunes and sandboxes only make copies, so they never count."""
    rows = read(before - window, before, namespace=namespace, workload=workload,
                kinds=("try.armed",))
    return rows[-1] if rows else None
