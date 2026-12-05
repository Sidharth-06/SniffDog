"""Outcome-aware fix memory.

Unlike a vector store of past text, every record here carries *what happened*:
whether the fix's predicted telemetry change materialised (confirmed / refuted /
aborted) and whether the incident came back afterwards (recurrence).  Retrieval
returns fix classes ranked by an empirical success estimate, plus the negative
results (what was tried and did not work) so the agent does not repeat itself.

Simulated runs are stored but, by default, never counted as evidence: a memory
that learns from fiction is worse than no memory.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from .db import Database
from .contract import REAL_EVIDENCE, TRIAL_OUTCOMES, Evidence, FixContract, Outcome
from .signature import IncidentSignature, similarity

_SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id TEXT PRIMARY KEY,
    seen_at REAL NOT NULL,
    failure_type TEXT NOT NULL,
    entity_type TEXT,
    entity_name TEXT,
    signature TEXT NOT NULL,
    prediction TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_incidents_failure ON incidents(failure_type, seen_at);
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    fix_class TEXT NOT NULL,
    source TEXT NOT NULL,
    contract TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed',
    outcome TEXT,
    evidence TEXT,
    detail TEXT NOT NULL DEFAULT '{}',
    approved_by TEXT,
    proposed_at REAL NOT NULL,
    finished_at REAL,
    recurred_count INTEGER NOT NULL DEFAULT 0,
    last_recurred_at REAL
);
CREATE INDEX IF NOT EXISTS idx_attempts_incident ON attempts(incident_id);
CREATE INDEX IF NOT EXISTS idx_attempts_class ON attempts(fix_class);
"""

_Z = 1.645  # one-sided 95% Wilson bound


def wilson_upper_bound(successes: float, trials: float, z: float = _Z) -> float:
    """The optimistic end of the same interval: how good a fix class could still turn out to be."""
    if trials <= 0:
        return 1.0
    p = successes / trials
    denom = 1 + z * z / trials
    centre = p + z * z / (2 * trials)
    margin = z * math.sqrt(p * (1 - p) / trials + z * z / (4 * trials * trials))
    return min(1.0, (centre + margin) / denom)


def wilson_lower_bound(successes: float, trials: float, z: float = _Z) -> float:
    """Conservative success-rate estimate; small samples are pulled toward 0."""
    if trials <= 0:
        return 0.0
    p = min(max(successes / trials, 0.0), 1.0)
    denom = 1 + z * z / trials
    centre = p + z * z / (2 * trials)
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * trials)) / trials)
    return max(0.0, (centre - margin) / denom)


@dataclass
class RecalledFix:
    fix_class: str
    attempts: int
    confirmed: int
    refuted: int
    aborted: int
    recurred: int
    score: float  # weighted Wilson lower bound of "fix held"
    mean_similarity: float
    last_seen: float
    incident_ids: list[str] = field(default_factory=list)
    exemplar: FixContract | None = None  # most recent contract that was confirmed and held
    suppressed: bool = False  # tried >=2 times on similar incidents and never confirmed
    upper: float = 1.0  # optimistic end of the same interval: how good it could still turn out to be

    def to_dict(self) -> dict:
        d = asdict(self)
        d["exemplar"] = self.exemplar.model_dump(mode="json") if self.exemplar else None
        return d


@dataclass
class ClassStats:
    fix_class: str
    trials: int
    successes: int
    recurred: int
    lower_bound: float

    @property
    def recurrence_rate(self) -> float:
        confirmed = self.successes + self.recurred
        return self.recurred / confirmed if confirmed else 0.0


@dataclass
class StoredAttempt:
    contract: FixContract
    status: str
    outcome: Outcome | None
    evidence: Evidence | None
    detail: dict
    approved_by: str | None
    proposed_at: float
    finished_at: float | None
    recurred_count: int


class FixMemory:
    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        half_life_days: float = 90.0,
        recurrence_window_days: float = 7.0,
        recurrence_min_gap_seconds: float = 300.0,
        recurrence_similarity: float = 0.8,
        count_simulated: bool = False,
        count_human: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.half_life_days = half_life_days
        self.recurrence_window = recurrence_window_days * 86400
        self.recurrence_min_gap = recurrence_min_gap_seconds
        self.recurrence_similarity = recurrence_similarity
        self.count_simulated = count_simulated
        self.count_human = count_human
        self._clock = clock
        self._db = Database(path)  # a SQLite file, or a postgresql:// URL for a team server
        self._lock = self._db.lock
        self._db.executescript(_SCHEMA)

    # ── incidents ────────────────────────────────────────────────────────

    def record_incident(self, prediction: dict) -> tuple[IncidentSignature, list[str]]:
        """Store the incident and flag earlier confirmed fixes that did not hold.

        Returns the signature and the ids of attempts newly marked as recurred.
        """
        incident_id = prediction.get("id") or ""
        if not incident_id:
            raise ValueError("prediction has no id")
        sig = IncidentSignature.from_prediction(prediction)
        now = self._clock()
        recurred: list[str] = []
        with self._db.transaction():
            # insert-first: of two servers seeing the same incident, exactly one counts its recurrences
            created = self._db.execute(
                "INSERT INTO incidents(id, seen_at, failure_type, entity_type, entity_name, signature, prediction)"
                " VALUES (?,?,?,?,?,?,?) ON CONFLICT (id) DO NOTHING",
                (incident_id, now, sig.failure_type, sig.entity_type, sig.entity_name, sig.to_json(),
                 json.dumps(prediction, default=str)),
            ).rowcount == 1
            if not created:
                self._db.execute(
                    "UPDATE incidents SET signature=?, prediction=? WHERE id=?",
                    (sig.to_json(), json.dumps(prediction, default=str), incident_id),
                )
                return sig, recurred

            rows = self._db.execute(
                """SELECT a.id, a.finished_at, i.signature FROM attempts a
                   JOIN incidents i ON i.id = a.incident_id
                   WHERE a.outcome=? AND a.finished_at IS NOT NULL
                     AND a.finished_at BETWEEN ? AND ? AND a.incident_id != ?""",
                (Outcome.CONFIRMED.value, now - self.recurrence_window, now - self.recurrence_min_gap, incident_id),
            ).fetchall()
            for row in rows:
                prior = IncidentSignature.from_json(row["signature"])
                if prior.entity_name != sig.entity_name:
                    continue
                if similarity(prior, sig) >= self.recurrence_similarity:
                    self._db.execute(
                        "UPDATE attempts SET recurred_count = recurred_count + 1, last_recurred_at=? WHERE id=?",
                        (now, row["id"]),
                    )
                    recurred.append(row["id"])
        return sig, recurred

    def get_prediction(self, incident_id: str) -> dict | None:
        """The incident payload as recorded at plan time (e.g. one that came from Alertmanager)."""
        with self._lock:
            row = self._db.execute("SELECT prediction FROM incidents WHERE id=?", (incident_id,)).fetchone()
        return json.loads(row["prediction"]) if row else None

    # ── attempts ─────────────────────────────────────────────────────────

    def add_proposed(self, contract: FixContract) -> None:
        with self._lock:
            # re-proposing an id starts it over (what INSERT OR REPLACE did), in SQL both engines accept
            self._db.execute(
                "INSERT INTO attempts(id, incident_id, fix_class, source, contract, status, proposed_at)"
                " VALUES (?,?,?,?,?, 'proposed', ?) ON CONFLICT (id) DO UPDATE SET"
                " incident_id=excluded.incident_id, fix_class=excluded.fix_class, source=excluded.source,"
                " contract=excluded.contract, status='proposed', proposed_at=excluded.proposed_at, outcome=NULL,"
                " evidence=NULL, detail='{}', approved_by=NULL, finished_at=NULL, recurred_count=0,"
                " last_recurred_at=NULL",
                (
                    contract.id,
                    contract.incident_id,
                    contract.fix_class,
                    contract.source,
                    contract.model_dump_json(),
                    self._clock(),
                ),
            )

    def get_attempt(self, contract_id: str) -> StoredAttempt | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM attempts WHERE id=?", (contract_id,)).fetchone()
        return self._to_attempt(row) if row else None

    def running_attempts(self) -> list[str]:
        """Contracts marked running: in-flight canaries, or ones orphaned by a crash."""
        with self._lock:
            rows = self._db.execute("SELECT id FROM attempts WHERE status='running'").fetchall()
        return [r["id"] for r in rows]

    def list_incidents(self, limit: int = 50) -> list[dict]:
        """Most recent incidents first, as recorded (predictions, Alertmanager alerts, ...)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, seen_at, prediction FROM incidents ORDER BY seen_at DESC LIMIT ?", (limit,)).fetchall()
        return [{**json.loads(r["prediction"]), "id": r["id"], "seen_at": r["seen_at"]} for r in rows]

    def list_attempts(self, *, since: float | None = None, statuses: list[str] | None = None,
                      limit: int = 200) -> list[StoredAttempt]:
        """Most recent attempts first (the fix tracker's raw feed)."""
        sql, args = "SELECT * FROM attempts WHERE 1=1", []
        if since is not None:
            sql += " AND COALESCE(finished_at, proposed_at) >= ?"
            args.append(since)
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args += statuses
        sql += " ORDER BY COALESCE(finished_at, proposed_at) DESC LIMIT ?"
        with self._lock:
            rows = self._db.execute(sql, (*args, limit)).fetchall()
        return [self._to_attempt(r) for r in rows]

    def attempts_for_incident(self, incident_id: str) -> list[StoredAttempt]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM attempts WHERE incident_id=? ORDER BY proposed_at", (incident_id,)
            ).fetchall()
        return [self._to_attempt(r) for r in rows]

    def claim(self, contract_id: str, approved_by: str | None) -> bool:
        """Atomically move proposed -> running. Exactly one caller wins; everyone else gets False."""
        with self._lock:
            cur = self._db.execute(
                "UPDATE attempts SET status='running', approved_by=? WHERE id=? AND status='proposed'",
                (approved_by, contract_id),
            )
            return cur.rowcount == 1

    def mark_running(self, contract_id: str, approved_by: str | None) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE attempts SET status='running', approved_by=? WHERE id=?", (approved_by, contract_id)
            )

    def annotate(self, contract_id: str, key: str, value) -> None:
        """Attach a note (e.g. a dry-run result) without consuming the proposal."""
        with self._db.transaction():  # read-modify-write: concurrent annotations must not drop each other
            row = self._db.execute("SELECT detail FROM attempts WHERE id=?" + self._db.for_update,
                                   (contract_id,)).fetchone()
            if not row:
                return
            detail = json.loads(row["detail"])
            detail[key] = value
            self._db.execute("UPDATE attempts SET detail=? WHERE id=?", (json.dumps(detail, default=str), contract_id))

    def record_outcome(
        self,
        contract_id: str,
        outcome: Outcome,
        evidence: Evidence,
        detail: dict | None = None,
        approved_by: str | None = None,
    ) -> None:
        with self._db.transaction():
            row = self._db.execute("SELECT detail, approved_by FROM attempts WHERE id=?" + self._db.for_update,
                                   (contract_id,)).fetchone()
            if not row:
                raise KeyError(contract_id)
            merged = json.loads(row["detail"])
            merged.update(detail or {})
            self._db.execute(
                "UPDATE attempts SET status='finished', outcome=?, evidence=?, detail=?, approved_by=?, finished_at=?"
                " WHERE id=?",
                (
                    outcome.value,
                    evidence.value,
                    json.dumps(merged, default=str),
                    approved_by or row["approved_by"],
                    self._clock(),
                    contract_id,
                ),
            )

    # ── retrieval ────────────────────────────────────────────────────────

    def recall(
        self,
        signature: IncidentSignature,
        *,
        k: int = 5,
        min_similarity: float = 0.5,
        exclude_incident: str | None = None,
    ) -> list[RecalledFix]:
        now = self._clock()
        with self._lock:
            inc_rows = self._db.execute(
                "SELECT id, signature, seen_at FROM incidents WHERE failure_type=? ORDER BY seen_at DESC LIMIT 1000",
                (signature.failure_type,),
            ).fetchall()
            sims: dict[str, float] = {}
            for r in inc_rows:
                if r["id"] == exclude_incident:
                    continue
                s = similarity(signature, IncidentSignature.from_json(r["signature"]))
                if s >= min_similarity:
                    sims[r["id"]] = s
            if not sims:
                return []
            marks = ",".join("?" * len(sims))
            att_rows = self._db.execute(
                f"SELECT * FROM attempts WHERE incident_id IN ({marks}) AND outcome IS NOT NULL AND source != 'agent'",
                tuple(sims),
            ).fetchall()

        groups: dict[str, dict] = {}
        for row in att_rows:
            att = self._to_attempt(row)
            if not self._counts(att):
                continue
            g = groups.setdefault(
                row["fix_class"],
                dict(n=0.0, s=0.0, attempts=0, confirmed=0, refuted=0, aborted=0, recurred=0,
                     sims=[], last=0.0, ids=set(), exemplar=None, ex_ts=0.0),
            )
            sim = sims[row["incident_id"]]
            finished = att.finished_at or att.proposed_at
            age_days = max(0.0, (now - finished) / 86400)
            w = sim * 0.5 ** (age_days / self.half_life_days)
            held = att.outcome is Outcome.CONFIRMED and att.recurred_count == 0
            g["n"] += w
            g["s"] += w if held else 0.0
            g["attempts"] += 1
            g["sims"].append(sim)
            g["ids"].add(row["incident_id"])
            g["last"] = max(g["last"], finished)
            if att.outcome is Outcome.CONFIRMED:
                g["confirmed"] += 1
            elif att.outcome is Outcome.REFUTED:
                g["refuted"] += 1
            elif att.outcome is Outcome.ABORTED:
                g["aborted"] += 1
            if att.recurred_count:
                g["recurred"] += 1
            if held and finished >= g["ex_ts"]:
                g["exemplar"], g["ex_ts"] = att.contract, finished

        recalled: list[RecalledFix] = []
        for fix_class, g in groups.items():
            if g["attempts"] == 0:
                continue
            recalled.append(
                RecalledFix(
                    fix_class=fix_class,
                    attempts=g["attempts"],
                    confirmed=g["confirmed"],
                    refuted=g["refuted"],
                    aborted=g["aborted"],
                    recurred=g["recurred"],
                    score=round(wilson_lower_bound(g["s"], g["n"]), 4),
                    mean_similarity=round(sum(g["sims"]) / len(g["sims"]), 4),
                    last_seen=g["last"],
                    incident_ids=sorted(g["ids"]),
                    exemplar=g["exemplar"],
                    suppressed=g["attempts"] >= 2 and g["confirmed"] == 0,
                    upper=round(wilson_upper_bound(g["s"], g["n"]), 4),
                )
            )
        recalled.sort(key=lambda r: (r.score, r.last_seen), reverse=True)
        return recalled[:k]

    def backtest(self, signature: IncidentSignature, fix_class: str, *, limit: int = 10) -> dict:
        """'Would this have worked before?' — every counted prior attempt of this fix class on similar incidents."""
        rows = []
        with self._lock:
            inc_rows = self._db.execute(
                "SELECT id, signature FROM incidents WHERE failure_type=?", (signature.failure_type,)
            ).fetchall()
            sims = {r["id"]: similarity(signature, IncidentSignature.from_json(r["signature"])) for r in inc_rows}
            att_rows = self._db.execute(
                "SELECT * FROM attempts WHERE fix_class=? AND outcome IS NOT NULL AND source != 'agent' ORDER BY finished_at DESC",
                (fix_class,),
            ).fetchall()
        for row in att_rows:
            sim = sims.get(row["incident_id"], 0.0)
            att = self._to_attempt(row)
            if sim < 0.5 or not self._counts(att):
                continue
            rows.append(
                {
                    "incident_id": row["incident_id"],
                    "similarity": sim,
                    "outcome": att.outcome.value if att.outcome else None,
                    "recurred": att.recurred_count > 0,
                    "contract_id": row["id"],
                }
            )
        rows = rows[:limit]
        held = sum(1 for r in rows if r["outcome"] == Outcome.CONFIRMED.value and not r["recurred"])
        return {"fix_class": fix_class, "matches": len(rows), "held": held, "rows": rows}

    def class_stats(self, fix_class: str) -> ClassStats:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM attempts WHERE fix_class=? AND outcome IS NOT NULL AND source != 'agent'", (fix_class,)
            ).fetchall()
        trials = successes = recurred = 0
        for row in rows:
            att = self._to_attempt(row)
            if not self._counts(att):
                continue
            trials += 1
            if att.outcome is Outcome.CONFIRMED and att.recurred_count == 0:
                successes += 1
            if att.recurred_count:
                recurred += 1
        return ClassStats(fix_class, trials, successes, recurred, round(wilson_lower_bound(successes, trials), 4))

    def source_calibration(self, source: str, min_trials: int = 5) -> float | None:
        """Empirical hit-rate (Wilson bound) of proposals from one source, or None if too few trials."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM attempts WHERE source=? AND outcome IS NOT NULL", (source,)
            ).fetchall()
        trials = successes = 0
        for row in rows:
            att = self._to_attempt(row)
            if not self._counts(att):
                continue
            trials += 1
            successes += 1 if att.outcome is Outcome.CONFIRMED and att.recurred_count == 0 else 0
        if trials < min_trials:
            return None
        return wilson_lower_bound(successes, trials)

    def overview(self) -> dict:
        with self._lock:
            n_inc = self._db.execute("SELECT COUNT(*) c FROM incidents").fetchone()["c"]
            rows = self._db.execute("SELECT outcome, evidence, COUNT(*) c FROM attempts GROUP BY outcome, evidence").fetchall()
        by_outcome: dict[str, int] = {}
        simulated = 0
        for r in rows:
            key = r["outcome"] or "pending"
            by_outcome[key] = by_outcome.get(key, 0) + r["c"]
            if r["evidence"] == Evidence.SIMULATED.value:
                simulated += r["c"]
        return {
            "incidents": n_inc,
            "attempts_by_outcome": by_outcome,
            "simulated_attempts": simulated,
            "counting_simulated": self.count_simulated,
            "counting_human_attested": self.count_human,
        }

    # ── helpers ──────────────────────────────────────────────────────────

    def _counts(self, att: StoredAttempt) -> bool:
        if att.outcome not in TRIAL_OUTCOMES:
            return False
        if att.evidence in REAL_EVIDENCE:
            return True
        if att.evidence is Evidence.HUMAN:
            return self.count_human
        return self.count_simulated

    @staticmethod
    def _to_attempt(row) -> StoredAttempt:
        return StoredAttempt(
            contract=FixContract.model_validate_json(row["contract"]),
            status=row["status"],
            outcome=Outcome(row["outcome"]) if row["outcome"] else None,
            evidence=Evidence(row["evidence"]) if row["evidence"] else None,
            detail=json.loads(row["detail"] or "{}"),
            approved_by=row["approved_by"],
            proposed_at=row["proposed_at"],
            finished_at=row["finished_at"],
            recurred_count=row["recurred_count"],
        )

    def close(self) -> None:
        with self._lock:
            self._db.close()
