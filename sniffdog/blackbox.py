"""`sniffdog brief --live`: record every death at the moment it happens, so the morning brief has the evidence.

When a container dies, Kubernetes keeps its previous logs only until the pod goes, and its events for an hour.
The recorder watches pods and warning events, and on a death stores a dossier on this machine: what died, how,
its last log lines (redacted), its events, its settings (env names only, never values), and the rollout before it.

The store is SQLite at ``HOME/blackbox/blackbox.sqlite3``, kept 14 days. Nothing leaves this machine.
"""

from __future__ import annotations

import json
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

from backend.harness import casualties as C

RETENTION_DAYS = 14
LOG_LINES = 200


def db_path() -> Path:
    from . import backends

    return Path(backends.HOME) / "blackbox" / "blackbox.sqlite3"


SCHEMA = """
CREATE TABLE IF NOT EXISTS deaths (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  recorded REAL NOT NULL,
  finished REAL,
  started REAL,
  namespace TEXT NOT NULL,
  workload TEXT,
  kind TEXT,
  pod TEXT NOT NULL,
  container TEXT NOT NULL DEFAULT '',
  reason TEXT,
  exit_code INTEGER,
  restart_count INTEGER NOT NULL DEFAULT 0,
  image TEXT,
  resources TEXT,
  env_names TEXT,
  node TEXT,
  message TEXT,
  logs TEXT,
  events TEXT,
  revision TEXT,
  since_rollout REAL,
  UNIQUE(namespace, pod, container, restart_count, reason)
);
CREATE INDEX IF NOT EXISTS deaths_when ON deaths(finished);
CREATE TABLE IF NOT EXISTS events (
  uid TEXT PRIMARY KEY,
  namespace TEXT,
  kind TEXT,
  name TEXT,
  reason TEXT,
  message TEXT,
  count INTEGER,
  first REAL,
  last REAL
);
CREATE INDEX IF NOT EXISTS events_when ON events(last);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


class Store:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or db_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(self.path), timeout=5, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)
        self.lock = threading.Lock()

    @classmethod
    def existing(cls) -> "Store | None":
        return cls() if db_path().is_file() else None

    def close(self) -> None:
        self.con.close()

    def add_death(self, d: dict) -> bool:
        """True when this death is new (the same death seen again after a re-list is ignored)."""
        cols = ["recorded", "finished", "started", "namespace", "workload", "kind", "pod", "container", "reason",
                "exit_code", "restart_count", "image", "resources", "env_names", "node", "message", "logs", "events",
                "revision", "since_rollout"]
        row = {**{k: None for k in cols}, **d, "recorded": d.get("recorded") or time.time()}
        for k in ("resources", "env_names", "logs", "events"):
            if row[k] is not None and not isinstance(row[k], str):
                row[k] = json.dumps(row[k])
        row["container"] = row["container"] or ""
        row["restart_count"] = row["restart_count"] or 0
        with self.lock, self.con:
            cur = self.con.execute(f"INSERT OR IGNORE INTO deaths ({','.join(cols)}) VALUES "
                                   f"({','.join('?' * len(cols))})", [row[k] for k in cols])
            return cur.rowcount == 1

    def add_event(self, e: dict) -> None:
        with self.lock, self.con:
            self.con.execute(
                "INSERT INTO events (uid, namespace, kind, name, reason, message, count, first, last) VALUES "
                "(?,?,?,?,?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET count=excluded.count, last=excluded.last, "
                "message=excluded.message",
                [e["uid"], e.get("namespace"), e.get("kind"), e.get("name"), e.get("reason"), e.get("message"),
                 e.get("count") or 1, e.get("first"), e.get("last")])

    def deaths(self, since: float, namespaces: Iterable[str] | None = None) -> list[dict]:
        rows = self.con.execute("SELECT * FROM deaths WHERE COALESCE(finished, recorded) >= ? ORDER BY finished",
                                [since]).fetchall()
        out = []
        wanted = set(namespaces) if namespaces is not None else None
        for r in rows:
            d = dict(r)
            if wanted is not None and d["namespace"] not in wanted:
                continue
            for k in ("resources", "env_names", "logs", "events"):
                try:
                    d[k] = json.loads(d[k]) if d[k] else ([] if k != "resources" else {})
                except ValueError:
                    d[k] = [] if k != "resources" else {}
            d["at"] = d.get("finished") or d.get("recorded")
            out.append(d)
        return out

    def events(self, since: float) -> list[dict]:
        rows = self.con.execute("SELECT * FROM events WHERE last >= ?", [since]).fetchall()
        return [{"type": "Warning", "reason": r["reason"], "message": r["message"], "count": r["count"],
                 "lastTimestamp": r["last"], "involvedObject": {"namespace": r["namespace"], "kind": r["kind"],
                                                                "name": r["name"]},
                 "metadata": {"namespace": r["namespace"]}} for r in rows]

    def prune(self, now: float | None = None) -> int:
        cut = (now or time.time()) - RETENTION_DAYS * 86400
        with self.lock, self.con:
            n = self.con.execute("DELETE FROM deaths WHERE COALESCE(finished, recorded) < ?", [cut]).rowcount
            n += self.con.execute("DELETE FROM events WHERE last < ?", [cut]).rowcount
        return n

    def set_meta(self, key: str, value) -> None:
        with self.lock, self.con:
            self.con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", [key, json.dumps(value)])

    def meta(self, key: str, default=None):
        row = self.con.execute("SELECT value FROM meta WHERE key=?", [key]).fetchone()
        return json.loads(row["value"]) if row else default

    def summary(self) -> dict:
        n, first, last = self.con.execute(
            "SELECT COUNT(*), MIN(COALESCE(finished, recorded)), MAX(COALESCE(finished, recorded)) FROM deaths"
        ).fetchone()
        events = self.con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return {"deaths": n, "first": first, "last": last, "events": events, "heartbeat": self.meta("heartbeat"),
                "started": self.meta("started"), "scope": self.meta("scope")}


# ── turning watch events into deaths ─────────────────────────────────────────

def env_names(container: dict) -> list[str]:
    return [e.get("name", "") for e in container.get("env") or []]


class Tracker:
    """Remembers each container's restart count, so a re-list or a duplicate event never makes a second dossier."""

    def __init__(self) -> None:
        self.seen: dict[tuple[str, str, str], tuple[int, float | None]] = {}
        self.failed: set[tuple[str, str]] = set()

    def deaths(self, pod: dict, *, first_sight_window: float = 180.0, now: float | None = None) -> list[dict]:
        """New deaths in this pod since it was last seen. A pod seen for the first time contributes only a death
        that happened in the last few minutes (its logs are still there to capture)."""
        now = now or time.time()
        meta, st, spec = pod.get("metadata") or {}, pod.get("status") or {}, pod.get("spec") or {}
        ns, name = meta.get("namespace", ""), meta.get("name", "")
        out = []
        if st.get("reason") == "Evicted" or (st.get("phase") == "Failed" and (ns, name) not in self.failed):
            if (ns, name) not in self.failed:
                self.failed.add((ns, name))
                out.append({"namespace": ns, "pod": name, "container": "", "reason": st.get("reason") or "Failed",
                            "restart_count": 0, "finished": now, "message": (st.get("message") or "")[:500]})
            return out
        specs = {c.get("name"): c for c in spec.get("containers") or []}
        for c in st.get("containerStatuses") or []:
            key = (ns, name, c.get("name", ""))
            restarts = c.get("restartCount") or 0
            last = (c.get("lastState") or {}).get("terminated") or {}
            finished = C.ts(last.get("finishedAt"))
            prev = self.seen.get(key)
            self.seen[key] = (restarts, finished)
            if not last or finished is None:
                continue
            if prev is None:
                if now - finished > first_sight_window:
                    continue
            elif restarts <= prev[0] and finished == prev[1]:
                continue
            sc = specs.get(c.get("name"), {})
            out.append({"namespace": ns, "pod": name, "container": c.get("name", ""),
                        "reason": last.get("reason") or "Error", "exit_code": last.get("exitCode"),
                        "restart_count": restarts, "started": C.ts(last.get("startedAt")), "finished": finished,
                        "message": (last.get("message") or "")[:500], "image": sc.get("image") or c.get("image"),
                        "resources": sc.get("resources") or {}, "env_names": env_names(sc),
                        "node": spec.get("nodeName")})
        return out

    def forget(self, pod: dict) -> None:
        meta = pod.get("metadata") or {}
        ns, name = meta.get("namespace", ""), meta.get("name", "")
        for key in [k for k in self.seen if k[:2] == (ns, name)]:
            self.seen.pop(key, None)
        self.failed.discard((ns, name))


def archived_event(e: dict) -> dict | None:
    if e.get("type") != "Warning":
        return None
    meta, obj = e.get("metadata") or {}, e.get("involvedObject") or {}
    from backend.harness.redaction import redact

    msg, _ = redact((e.get("message") or "")[:500])
    return {"uid": meta.get("uid") or f"{meta.get('namespace')}/{meta.get('name')}",
            "namespace": obj.get("namespace") or meta.get("namespace"), "kind": obj.get("kind"),
            "name": obj.get("name"), "reason": e.get("reason"), "message": msg, "count": e.get("count") or 1,
            "first": C.ts(e.get("firstTimestamp")) or C.ts(e.get("eventTime")),
            "last": C.ts(e.get("lastTimestamp")) or C.ts(e.get("eventTime")) or time.time()}


def clean_logs(raw: str) -> list[str]:
    from backend.harness.model import sanitize_log_lines
    from backend.harness.redaction import redact

    lines = sanitize_log_lines((raw or "").splitlines(), max_lines=LOG_LINES, max_len=300)
    text, _ = redact("\n".join(lines))
    return text.splitlines()


# ── the recorder ─────────────────────────────────────────────────────────────

class Recorder:
    """Watches pods and warning events and turns deaths into dossiers. Clients are duck-typed (tests pass fakes)."""

    def __init__(self, core, apps, store: Store, namespaces: list[str] | None,
                 on_death: Callable[[dict], None] | None = None, stream: Callable | None = None) -> None:
        self.core, self.apps, self.store = core, apps, store
        self.namespaces = namespaces  # None = every namespace the account can see (minus system ones)
        self.on_death = on_death or (lambda d: None)
        self.tracker = Tracker()
        self.captured = 0
        self.last: dict | None = None
        self.problem = ""
        self.stop = threading.Event()
        self._stream = stream  # a function (list_fn, **kw) -> iterable of watch events; default kubernetes.watch
        self._q: "queue.Queue[tuple[str, dict]]" = queue.Queue()
        self.include_system = False

    # where to look
    def _wanted(self, ns: str) -> bool:
        if self.namespaces is not None:
            return ns in self.namespaces
        return self.include_system or not C.is_system(ns)

    def _lists(self):
        """(pod list fn, event list fn, kwargs), namespaced when one namespace is watched."""
        if self.namespaces and len(self.namespaces) == 1:
            ns = self.namespaces[0]
            return (lambda **kw: self.core.list_namespaced_pod(ns, **kw),
                    lambda **kw: self.core.list_namespaced_event(ns, **kw))
        return self.core.list_pod_for_all_namespaces, self.core.list_event_for_all_namespaces

    # capturing a dossier
    def capture(self, d: dict) -> dict:
        from backend.harness.executors import _api_dict

        ns, pod = d["namespace"], d["pod"]
        if d.get("container"):
            try:
                raw = self.core.read_namespaced_pod_log(pod, ns, container=d["container"], previous=True,
                                                        tail_lines=LOG_LINES)
                d["logs"] = clean_logs(raw)
            except Exception:  # noqa: BLE001 - the pod may be gone already; the rest of the dossier still helps
                d["logs"] = []
        try:
            evs = _api_dict(self.core.list_namespaced_event(
                ns, field_selector=f"involvedObject.name={pod}")).get("items") or []
            from backend.harness.redaction import redact

            d["events"] = [redact(f"{e.get('reason')}: {(e.get('message') or '')[:240]}")[0] for e in evs[-15:]]
        except Exception:  # noqa: BLE001
            d["events"] = []
        try:
            p = _api_dict(self.core.read_namespaced_pod(pod, ns))
            kind, name = C.owner_of(p, {})
            refs = (p.get("metadata") or {}).get("ownerReferences") or []
            rs_name = next((r.get("name") for r in refs if r.get("kind") == "ReplicaSet"), None)
            if rs_name and self.apps is not None:
                rs = _api_dict(self.apps.read_namespaced_replica_set(rs_name, ns))
                rmeta = rs.get("metadata") or {}
                d["revision"] = (rmeta.get("annotations") or {}).get("deployment.kubernetes.io/revision")
                created = C.ts(rmeta.get("creationTimestamp"))
                if created and d.get("finished"):
                    d["since_rollout"] = d["finished"] - created
                dep = next((r.get("name") for r in rmeta.get("ownerReferences") or [] if r.get("kind") == "Deployment"),
                           None)
                if dep:
                    kind, name = "Deployment", dep
            d.setdefault("kind", kind)
            d.setdefault("workload", name)
        except Exception:  # noqa: BLE001
            d.setdefault("kind", "Deployment")
            d.setdefault("workload", C.workload_of_pod_name(pod))
        from backend.harness.redaction import redact as _redact

        d["message"] = _redact(d["message"])[0] if d.get("message") else ""
        return d

    def handle_pod(self, kind: str, pod: dict) -> None:
        ns = (pod.get("metadata") or {}).get("namespace", "")
        if not self._wanted(ns):
            return
        if kind == "DELETED":
            self.tracker.forget(pod)
            return
        for d in self.tracker.deaths(pod):
            d = self.capture(d)
            if self.store.add_death(d):
                self.captured += 1
                self.last = d
                self.on_death(d)

    def handle_event(self, e: dict) -> None:
        a = archived_event(e)
        if a and self._wanted(a.get("namespace") or ""):
            self.store.add_event(a)

    def _watch(self, what: str, list_fn, **kw) -> None:
        """One watch, resumed from its last resourceVersion, relisted on 410 Gone, reconnected with back-off."""
        from backend.harness.executors import _api_dict

        rv, delay = None, 1.0
        while not self.stop.is_set():
            try:
                if rv is None:
                    listing = _api_dict(list_fn(**kw))
                    rv = (listing.get("metadata") or {}).get("resourceVersion")
                    for item in listing.get("items") or []:
                        self._q.put((what, {"type": "ADDED", "object": item}))
                stream = self._stream or _kube_stream
                for ev in stream(list_fn, resource_version=rv, timeout_seconds=240, **kw):
                    if self.stop.is_set():
                        return
                    obj = ev.get("object")
                    obj = _api_dict(obj) if obj is not None and not isinstance(obj, dict) else (obj or {})
                    if ev.get("type") == "ERROR":
                        if (obj.get("code") or 0) == 410:
                            rv = None
                            break
                        continue
                    rv = (obj.get("metadata") or {}).get("resourceVersion") or rv
                    self._q.put((what, {"type": ev.get("type"), "object": obj}))
                delay = 1.0
                self.problem = ""
            except Exception as exc:  # noqa: BLE001 - keep recording: back off and reconnect
                if getattr(exc, "status", None) == 410:
                    rv = None
                    continue
                self.problem = str(getattr(exc, "reason", "") or exc).splitlines()[0][:120] if str(exc) else \
                    type(exc).__name__
                self.stop.wait(delay)
                delay = min(30.0, delay * 2)

    def start(self) -> list[threading.Thread]:
        pods, events = self._lists()
        threads = [threading.Thread(target=self._watch, args=("pod", pods), daemon=True),
                   threading.Thread(target=self._watch, args=("event", events),
                                    kwargs={"field_selector": "type=Warning"}, daemon=True)]
        for t in threads:
            t.start()
        return threads

    def pump(self, timeout: float = 0.5) -> int:
        """Handle what the watches delivered; returns how many items were handled."""
        n = 0
        try:
            while True:
                what, ev = self._q.get(timeout=timeout if n == 0 else 0)
                n += 1
                try:
                    if what == "pod":
                        self.handle_pod(ev["type"], ev["object"])
                    else:
                        self.handle_event(ev["object"])
                except Exception:  # noqa: BLE001 - one bad object never stops the recorder
                    continue
        except queue.Empty:
            return n


def _kube_stream(list_fn, **kw):
    from kubernetes import watch

    w = watch.Watch()
    for ev in w.stream(list_fn, **kw):
        yield {"type": ev.get("type"), "object": ev.get("raw_object") or ev.get("object")}


def heartbeat(store: Store, scope: str) -> None:
    store.set_meta("heartbeat", time.time())
    store.set_meta("scope", scope)


def scope_words(namespaces: list[str] | None, include_system: bool) -> str:
    if namespaces:
        return ", ".join(namespaces)
    return "every namespace" + ("" if include_system else " except system ones")

