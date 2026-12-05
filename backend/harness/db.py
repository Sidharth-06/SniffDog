"""One small database layer for fix memory and the team workspace: SQLite solo, Postgres for teams.

    FixMemory("runs/fix_memory.sqlite3")                 # solo / CLI: a file, zero setup
    FixMemory("postgresql://user:pw@host/sniffdog")      # team server: any Postgres (RDS, Cloud SQL,
                                                         # Supabase, Neon, CloudNativePG in-cluster)

The SQL in this package is written once, in the subset both engines accept (``INSERT ... ON
CONFLICT``, ``COALESCE``, ``?`` placeholders). This layer only bridges what differs:

* placeholders: ``?`` -> ``%s`` (and literal ``%`` escaped) on Postgres;
* DDL: ``REAL`` -> ``DOUBLE PRECISION`` (Postgres ``REAL`` is 4 bytes: epoch timestamps would lose
  seconds), ``INTEGER`` -> ``BIGINT``;
* transactions: ``transaction()`` makes a read-modify-write atomic across processes
  (``BEGIN IMMEDIATE`` on SQLite; a real transaction on Postgres), optionally holding a named
  advisory lock (Postgres) so concurrent servers cannot both append receipt #N;
* ``for_update`` row locks where Postgres needs them and SQLite has no syntax for them.

Rows come back as mappings (``row["col"]``, ``dict(row)``) on both engines.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence


def is_postgres(url: str | Path) -> bool:
    return str(url).startswith(("postgresql://", "postgres://", "postgresql+psycopg://"))


def normalize(url: str) -> str:
    """Accept SQLAlchemy-style URLs (postgresql+psycopg://) wherever a libpq URL is expected."""
    return re.sub(r"^postgres(ql)?\+psycopg2?://", "postgresql://", url)


def database_url(specific_env: str, default: str) -> str:
    """One switch for everything: SNIFFDOG_DATABASE_URL, unless a store-specific variable overrides it."""
    import os

    return normalize(os.getenv(specific_env) or os.getenv("SNIFFDOG_DATABASE_URL") or default)


class Database:
    def __init__(self, url: str | Path = ":memory:") -> None:
        self.url = normalize(str(url))
        self.dialect = "postgres" if is_postgres(url) else "sqlite"
        self.lock = threading.RLock()  # one connection, shared by threads of this process
        self._depth = 0  # nested transaction() calls join the outer one
        if self.dialect == "postgres":
            import psycopg
            from psycopg.rows import dict_row

            # autocommit: single statements commit at once; multi-statement work uses transaction().
            # prepare_threshold=None: no server-side prepared statements, so transaction-pooling proxies
            # (PgBouncer, Supabase/Neon poolers) and PGlite work.
            self._conn = psycopg.connect(self.url, autocommit=True, row_factory=dict_row, prepare_threshold=None)
        else:
            if self.url != ":memory:":
                Path(self.url).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.url, check_same_thread=False, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL" if self.url != ":memory:" else "PRAGMA journal_mode=MEMORY")
            self._conn.execute("PRAGMA busy_timeout=10000")  # wait for another process's write instead of failing

    # ── statements ───────────────────────────────────────────────────────────

    def _sql(self, sql: str) -> str:
        if self.dialect == "postgres":
            return sql.replace("%", "%%").replace("?", "%s")
        return sql

    def execute(self, sql: str, params: Sequence[Any] = ()):
        with self.lock:
            return self._conn.execute(self._sql(sql), tuple(params))

    def executescript(self, ddl: str) -> None:
        with self.lock:
            if self.dialect == "sqlite":
                self._conn.executescript(ddl)
                return
            ddl = re.sub(r"\bREAL\b", "DOUBLE PRECISION", ddl)
            ddl = re.sub(r"\bINTEGER\b", "BIGINT", ddl)
            with self._conn.transaction():
                for stmt in (s.strip() for s in ddl.split(";")):
                    if stmt:
                        self._conn.execute(stmt)

    def commit(self) -> None:
        """Kept for callers written against sqlite3; statements outside transaction() already commit."""
        if self.dialect == "sqlite" and self._depth == 0 and self._conn.in_transaction:
            self._conn.commit()

    @property
    def for_update(self) -> str:
        """Row-lock suffix for SELECTs inside transaction() (Postgres only; SQLite locks the whole DB)."""
        return " FOR UPDATE" if self.dialect == "postgres" else ""

    @contextmanager
    def transaction(self, advisory_lock: str | None = None) -> Iterator["Database"]:
        """All statements inside commit together or not at all, serialised across processes."""
        with self.lock:
            if self._depth:  # nested: part of the enclosing transaction
                self._depth += 1
                try:
                    yield self
                finally:
                    self._depth -= 1
                return
            self._depth = 1
            try:
                if self.dialect == "postgres":
                    with self._conn.transaction():
                        if advisory_lock:
                            self._conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (advisory_lock,))
                        yield self
                else:
                    self._conn.execute("BEGIN IMMEDIATE")  # takes the write lock up front: no lost updates
                    try:
                        yield self
                    except BaseException:
                        self._conn.execute("ROLLBACK")
                        raise
                    self._conn.execute("COMMIT")
            finally:
                self._depth = 0

    def close(self) -> None:
        with self.lock:
            self._conn.close()
