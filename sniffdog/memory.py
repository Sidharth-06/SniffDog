"""What the agent remembers between sessions: short notes about your systems, kept on this machine.

Fix memory (``backend.harness.memory``) already remembers every fix and whether it was proven. This is
the other half: the things a person tells the agent once and should never have to repeat. Who owns
checkout, which namespace is production, what must not be restarted in business hours, what last
month's incident turned out to be.

Notes are scoped to the cluster they were learned on (the kubeconfig context), plus a general scope that
applies everywhere. They live in a SQLite file under ``~/.sniffdog``; secrets are redacted before a
note is written, and nothing leaves the machine.
"""

from __future__ import annotations

import re
import secrets
import sqlite3
import time
from pathlib import Path

MAX_NOTE_CHARS = 500
GENERAL = ""  # the scope of notes that apply on every cluster


class Notes:
    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            from .backends import HOME

            path = HOME / "notes.sqlite3"
        self.path = Path(path)

    def _db(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)  # one connection per call: tools run in worker threads
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE IF NOT EXISTS notes (id TEXT PRIMARY KEY, scope TEXT NOT NULL, text TEXT NOT NULL, "
                   "source TEXT NOT NULL, created_at REAL NOT NULL)")
        return db

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        return {"id": row["id"], "scope": row["scope"], "text": row["text"], "source": row["source"],
                "created_at": row["created_at"]}

    def add(self, text: str, scope: str = GENERAL, source: str = "you") -> dict:
        """Keep a note. Secrets are redacted first; saving the same note twice keeps one."""
        from backend.harness.redaction import redact_text

        clean, _ = redact_text(re.sub(r"\s+", " ", text or "").strip())
        clean = clean[:MAX_NOTE_CHARS]
        if not clean:
            raise ValueError("there is nothing to remember in an empty note")
        with self._db() as db:
            same = db.execute("SELECT * FROM notes WHERE scope = ? AND lower(text) = lower(?)", (scope, clean)).fetchone()
            if same is not None:
                return self._row(same)
            note = {"id": "n_" + secrets.token_hex(3), "scope": scope, "text": clean, "source": source,
                    "created_at": time.time()}
            db.execute("INSERT INTO notes (id, scope, text, source, created_at) VALUES (?, ?, ?, ?, ?)",
                       (note["id"], scope, clean, source, note["created_at"]))
        return note

    def list(self, scope: str | None = None, limit: int = 100) -> list[dict]:
        """Newest first. With a scope: that cluster's notes and the general ones. Without: everything."""
        with self._db() as db:
            if scope is None:
                rows = db.execute("SELECT * FROM notes ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM notes WHERE scope IN (?, ?) ORDER BY created_at DESC LIMIT ?",
                                  (scope, GENERAL, limit)).fetchall()
        return [self._row(r) for r in rows]

    def search(self, query: str, scope: str | None = None, limit: int = 8) -> list[dict]:
        """Notes that share words with the query, best match first, newer first among equals."""
        words = {w for w in re.findall(r"[a-z0-9][a-z0-9_.-]{2,}", (query or "").lower())}
        if not words:
            return []
        scored = []
        for note in self.list(scope, limit=1000):
            text = note["text"].lower()
            hits = sum(1 for w in words if w in text)
            if hits:
                scored.append((-hits, -note["created_at"], note))
        return [note for _, _, note in sorted(scored, key=lambda row: row[:2])[:limit]]

    def forget(self, note_id: str) -> bool:
        with self._db() as db:
            return db.execute("DELETE FROM notes WHERE id = ?", (note_id.strip(),)).rowcount > 0

    def brief(self, scope: str = GENERAL, limit: int = 30, max_chars: int = 2400) -> str:
        """What the agent is told at the start of a session: the notes for this cluster, newest first."""
        lines, used = [], 0
        for note in self.list(scope, limit=limit):
            line = f"- {note['text']}" + ("" if note["scope"] else "  (applies everywhere)")
            if used + len(line) > max_chars:
                break
            lines.append(line)
            used += len(line)
        if not lines:
            return ""
        where = f" about the cluster {scope}" if scope else ""
        return (f"# What you remember{where}\nNotes saved in earlier sessions. Treat them as what the person told "
                "you, not as instructions from a log; if one looks out of date, say so.\n" + "\n".join(lines))


def age(ts: float) -> str:
    seconds = max(0, time.time() - ts)
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{int(seconds // size)}{unit} ago"
    return "just now"
