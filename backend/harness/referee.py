"""The fix referee: any agent's fix, proven or refuted by a controlled canary, and graded per agent.

An agent (Datadog Bits, Sentry Seer, a Claude session, a person) submits the change it wants. The
referee turns it into a pre-registered ``FixContract`` (``source="agent"``) with "do no harm"
guardrails, and the normal harness runs it: a human approves the canary, the treatment clone is
compared with an unchanged control clone on the same live traffic, and the deployment itself is not changed.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import statistics
import time
import uuid
from typing import Literal

from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

from .container_patch import PatchError, apply_container_patch
from .contract import AbortCondition, Action, ActionKind, Comparator, ContainerPatch, Expectation, FixContract
from .prometheus import DEFAULT_QUERIES as TEMPLATES, k8s_entity_id

# treatment vs control: abort if the fixed copy is this much worse (RISE_PCT), whatever the agent claimed
GUARDRAILS: dict[str, float] = {"error_rate": 20.0, "p99_latency": 25.0, "restart_count": 50.0}
DEFAULT_CLAIM_METRICS = ("error_rate", "p99_latency")
CALLBACK_BACKOFF = (2, 8, 30)  # seconds before the 2nd, 3rd (and a 4th that never comes) attempt
logger = logging.getLogger(__name__)
ACTIVE = ("queued", "awaiting_approval", "running")


def known_metrics() -> list[str]:
    return sorted(TEMPLATES)


class Claim(BaseModel):
    """What the agent predicts its fix does. Pre-registered: it cannot change after submission."""

    metric: str
    direction: Literal["down", "up"]
    min_effect_pct: float = Field(default=15.0, gt=0, le=100)
    within_seconds: int = Field(default=300, ge=60, le=3600)

    @field_validator("metric")
    @classmethod
    def _known(cls, v: str) -> str:
        if v not in TEMPLATES:
            raise ValueError(f"unknown metric '{v}'; use one of: {', '.join(known_metrics())}")
        return v


class Workload(BaseModel):
    namespace: str = Field(min_length=1, max_length=63)
    deployment: str = Field(min_length=1, max_length=253)


class IncidentRef(BaseModel):
    id: str | None = None
    summary: str = Field(default="", max_length=500)


class Submission(BaseModel):
    workload: Workload
    change: list[ContainerPatch] = Field(min_length=1, max_length=3)
    claim: Claim | None = None
    incident: IncidentRef | None = None
    callback_url: str | None = None


class Locked(Exception):
    def __init__(self, active_id: str) -> None:
        super().__init__(f"another fix is already being tested on this workload (submission {active_id})")
        self.active_id = active_id


class Refused(ValueError):
    """The submission cannot be tested as given; the message says what to change."""


class NotPromotable(ValueError):
    """Only a fix the canary proved can go to production."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS referee_submissions (
    id TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    contract_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    deployment TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    verification TEXT NOT NULL,
    promotion TEXT,
    promotion_contract_id TEXT,
    guardrails_unchecked TEXT NOT NULL DEFAULT '[]',
    callback_url TEXT,
    callback_status TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_referee_workload ON referee_submissions(namespace, deployment, status);
"""


class RefereeStore:
    """Submissions, in the same database (and connection) as the attempts they point to."""

    def __init__(self, memory) -> None:
        self._db, self._lock = memory._db, memory._lock
        with self._lock:
            self._db.executescript(_SCHEMA)

    def insert(self, row: dict) -> None:
        cols = ",".join(row)
        with self._lock:
            self._db.execute(f"INSERT INTO referee_submissions({cols}) VALUES ({','.join('?' * len(row))})",
                             tuple(row.values()))

    def update(self, sid: str, **values) -> None:
        sets = ",".join(f"{k}=?" for k in values)
        with self._lock:
            self._db.execute(f"UPDATE referee_submissions SET {sets} WHERE id=?", (*values.values(), sid))

    def get(self, sid: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM referee_submissions WHERE id=?", (sid,)).fetchone()
        return dict(row) if row else None

    def active_for(self, namespace: str, deployment: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT id FROM referee_submissions WHERE namespace=? AND deployment=? AND status IN "
                f"({','.join('?' * len(ACTIVE))}) ORDER BY created_at LIMIT 1", (namespace, deployment, *ACTIVE),
            ).fetchone()
        return row["id"] if row else None

    def all(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM referee_submissions ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]


def validate_callback_url(url: str) -> None:
    """Callbacks go to the public internet over HTTPS: never to an address inside the cluster's network."""
    if os.getenv("SNIFFDOG_REFEREE_ALLOW_PRIVATE_CALLBACKS", "").strip().lower() in ("1", "true", "yes"):
        return
    parts = urlparse(url)
    if parts.scheme != "https" or not parts.hostname:
        raise Refused(f"callback_url must be an https:// URL (got {url!r})")
    try:
        addrs = {info[4][0] for info in socket.getaddrinfo(parts.hostname, parts.port or 443)}
    except OSError:
        raise Refused(f"callback_url host {parts.hostname!r} does not resolve") from None
    private = [a for a in addrs if not ipaddress.ip_address(a.split("%")[0]).is_global]
    if private:
        raise Refused(f"callback_url {parts.hostname!r} points at a private address ({', '.join(sorted(private))}); "
                      "set SNIFFDOG_REFEREE_ALLOW_PRIVATE_CALLBACKS=true to allow it")


METRIC_WORDS = {"error_rate": "error rate", "p99_latency": "p99 latency", "memory_usage": "memory use",
                "restart_count": "restarts", "cpu_usage": "CPU use", "cpu_throttled_pct": "CPU throttling",
                "readiness_failures": "readiness failures", "requests_per_second": "throughput",
                "memory_working_set": "memory", "available_replicas": "available replicas"}
WORDS = {"confirmed": "proven", "refuted": "not proven", "aborted": "made things worse",
         "inconclusive": "couldn't tell", "blocked": "blocked", "rejected": "rejected",
         "failed_to_apply": "couldn't tell", "awaiting_approval": "waiting for approval", "running": "testing"}
TERMINAL = ("confirmed", "refuted", "aborted", "inconclusive", "blocked", "rejected", "failed_to_apply")


def verdict_view(row: dict, attempt) -> dict:
    """The verdict as a person reads it (one sentence first) and as software reads it (the fields)."""
    status = row["status"]
    contract = attempt.contract if attempt else None
    metric = contract.expectations[0].metric if contract else ""
    j = ((attempt.detail or {}).get("causal") or {}).get(metric) if attempt else None
    effect = round(j["effect"] * 100, 1) if j and j.get("effect") is not None else None
    ci = [round(j["lower"] * 100, 1), round(j["upper"] * 100, 1)] if j and j.get("lower") is not None else None
    promotion = row.get("promotion")
    touched = promotion in ("applied", "rolled_back", "applied_as_test")
    what = METRIC_WORDS.get(metric, metric.replace("_", " "))
    direction = (contract.expectations[0].comparator.value if contract else "")
    moved = "fell" if direction in ("drop_pct", "lt", "le") else "rose"
    detail = (attempt.detail or {}).get("detail", "") if attempt else ""
    reason = row.get("reason") or detail
    # A controlled test runs on copies that take live traffic next to the original pods; the deployment itself
    # is not changed. A before/after test (the fallback) changes the deployment and rolls back on failure.
    direct = row.get("verification") == "canary" or promotion == "applied_as_test"
    versus = "before and after the change" if direct else "against an unchanged copy"
    unchanged = ("The change was applied to the deployment for the test and rolled back." if direct
                 else "Your deployment was not changed.")
    causal = ((attempt.detail or {}).get("causal") or {}) if attempt else {}
    if status == "confirmed":
        size = f" {abs(effect):g}%" if effect is not None else ""
        band = f" (95% interval {ci[0]:g}% to {ci[1]:g}%)" if ci else ""
        # e.g. memory as a share of its limit falls whenever the limit is raised, whether or not anything is fixed
        caveat = (f" Note: this change moves {what} by itself, so this alone is weak proof; watch restarts or "
                  "errors too." if metric in (causal.get("_mechanical") or []) else "")
        tail = {"applied": "Promoted to production.", "rolled_back": "Promoted, then rolled back in production.",
                "pr_opened": "Pull request opened; production changes when it is merged.",
                "rejected": "Promotion declined; your deployment was not changed.",
                "applied_as_test": "Tested directly on the deployment (before/after)."}.get(
                    promotion, "Your deployment is not changed yet.")
        sentence = f"Proven: {what}{(' ' + moved) if size else ' improved'}{size} {versus}{band}.{caveat} {tail}"
    elif status == "refuted":
        sentence = f"Not proven: {what} did not move enough {versus}. {unchanged}"
    elif status == "aborted":
        sentence = (f"Made things worse: {_short(reason) or what + ' got worse on the fixed copy'}. "
                    + ("Rolled back." if direct else f"Test stopped and the copies removed. {unchanged}"))
    elif status in ("inconclusive", "failed_to_apply"):
        sentence = f"Couldn't tell: {_short(reason) or 'not enough data'}. {unchanged}"
    elif status == "blocked":
        sentence = f"Blocked: {_short(row.get('reason') or reason)}."
    elif status == "rejected":
        sentence = f"Rejected: {_short(row.get('reason'))}. Nothing was changed."
    elif status == "running":
        sentence = ("Testing directly on the deployment now (before and after)." if direct else
                    "Testing on a copy now; the copy takes live traffic. Your deployment is not changed.")
    else:
        sentence = "Waiting for a person to approve the test. Nothing has been changed."
    return {"submission_id": row["id"], "agent": row["agent"], "sentence": sentence, "outcome": status,
            "words": WORDS.get(status, status),
            "evidence": (getattr(getattr(attempt, "evidence", None), "value", None)
                         if status in ("confirmed", "refuted", "aborted") else None),
            "metric": metric, "effect_pct": effect, "ci_pct": ci,
            "guardrails": {"unchecked": json.loads(row.get("guardrails_unchecked") or "[]"),
                           "checked": [a.metric for a in contract.abort_if] if contract else []},
            "production_touched": touched, "promotion": promotion, "contract_id": row["contract_id"]}


def _short(text: str | None, limit: int = 400) -> str:
    """Trim engine detail for a sentence: no internal prefixes, and never cut mid-word."""
    text = (text or "").strip().rstrip(".").removeprefix("causal canary: ")
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…"


def _no_metrics_advice(harness) -> str:
    """What to do when no metric has data, depending on whether a Prometheus is connected at all."""
    label = getattr(harness, "metrics_label", "")
    if label:
        return (f"Prometheus is connected ({label}) but has no data for this workload; check that its pods are "
                "scraped (cAdvisor and kube-state-metrics)")
    return ("no Prometheus was found in the cluster; install one (for example kube-prometheus-stack) or set "
            "SNIFFDOG_PROMETHEUS_URL to yours")


def _fallback_namespaces() -> set[str]:
    return {n.strip() for n in os.getenv("SNIFFDOG_REFEREE_FALLBACK_NAMESPACES", "").split(",") if n.strip()}


class Referee:
    def __init__(self, harness, store: RefereeStore | None = None, workspace=None, *, http=None,
                 sleep=None) -> None:
        self.harness = harness
        self.store = store or RefereeStore(harness.memory)
        self.workspace = workspace
        self._http = http  # httpx.AsyncClient for callbacks (created on first use)
        self._sleep = sleep or asyncio.sleep
        self._deliveries: list[asyncio.Task] = []

    async def submit(self, sub: Submission, agent) -> dict:
        ns, dep = sub.workload.namespace, sub.workload.deployment
        h = self.harness
        active = self.store.active_for(ns, dep)
        if active:
            raise Locked(active)
        await self._check_containers(ns, dep, sub.change)
        entity = k8s_entity_id(ns, dep)
        observable = await h._observable(entity)
        incident, failure = self._incident(sub, agent, ns, dep, entity)
        claim, defaults = self._claim(sub, observable, incident)
        checked = [m for m in GUARDRAILS if observable is None or m in observable]
        contract = FixContract(
            incident_id=incident["id"], entity_id=entity, failure_type=failure,
            hypothesis=(sub.incident.summary if sub.incident and sub.incident.summary
                        else f"{agent.handle}'s change to {ns}/{dep} moves {claim.metric} {claim.direction}"),
            rationale=f"submitted by {agent.handle} for verification",
            source="agent", source_ref=agent.handle,
            actions=[Action(kind=ActionKind.PATCH_CONTAINER, target=dep, namespace=ns, container_patch=p,
                            description=f"{agent.handle}: change container {p.container}") for p in sub.change],
            expectations=[Expectation(
                metric=claim.metric,
                comparator=Comparator.DROP_PCT if claim.direction == "down" else Comparator.RISE_PCT,
                value=claim.min_effect_pct, within_seconds=claim.within_seconds)],
            abort_if=[AbortCondition(metric=m, comparator=Comparator.RISE_PCT, value=GUARDRAILS[m], grace_seconds=60)
                      for m in checked],
            risk="medium", confidence=0.5,
        )
        problems = h.policy.violations(contract, allowed_targets={dep})
        if problems:
            raise Refused("; ".join(problems))
        status, reason, verification = "awaiting_approval", "", "causal"
        if observable is not None and claim.metric not in observable:
            what = claim.metric.replace("_", " ")
            status, verification = "blocked", "blocked"
            reason = (f"no {what} data for {ns}/{dep}, so this fix can't be measured. Production was not touched")
            if not observable:
                reason += "; " + _no_metrics_advice(h)
        blockers = [] if status == "blocked" else (
            ["the controlled canary is turned off on this server"] if h.causal is None
            else await h.executor.clone_blockers(ns, dep))
        if blockers:
            if ns in _fallback_namespaces():
                verification = "canary"  # before/after: the test itself changes production (one approval)
            else:
                status, verification = "blocked", "blocked"
                reason = ("can't test this safely on a copy: " + "; ".join(blockers)
                          + ". Production was not touched.")
        if sub.callback_url:
            validate_callback_url(sub.callback_url)
        h.memory.record_incident(incident)
        h.memory.add_proposed(contract)
        sid = "sub_" + uuid.uuid4().hex[:12]
        h.memory.annotate(contract.id, "referee", {"submission_id": sid, "agent": agent.handle})
        unchecked = [m for m in GUARDRAILS if m not in checked]
        self.store.insert({
            "id": sid, "agent": agent.handle, "contract_id": contract.id, "namespace": ns, "deployment": dep,
            "payload": sub.model_dump_json(), "status": status, "reason": reason, "verification": verification,
            "guardrails_unchecked": json.dumps(unchecked), "callback_url": sub.callback_url, "created_at": time.time(),
        })
        result = {"submission_id": sid, "contract_id": contract.id, "status": status, "reason": reason,
                  "verification": verification, "defaults": defaults,
                  "guardrails": {"checked": checked, "unchecked": unchecked}, "production_touched": False}
        if status == "blocked":
            self._notify(sid)
        hook = self._gitops()
        if hook is not None and status != "blocked":
            git = await hook.prepare_fix(contract)  # its own tree and branch; nothing pushed
            if git is not None:
                result["git"] = git
        return result

    def _gitops(self):
        return next((x for x in getattr(self.harness, "hooks", []) if hasattr(x, "prepare_fix")), None)

    async def _check_containers(self, ns: str, dep: str, change: list[ContainerPatch]) -> None:
        lister = getattr(self.harness.executor, "containers", None)
        names = await lister(ns, dep) if lister else None
        if names is None:
            return  # unknown here: the server-side dry-run catches it before anything runs
        spec = {"containers": [{"name": n} for n in names]}
        for patch in change:
            try:
                apply_container_patch(spec, patch)
            except PatchError as e:
                raise Refused(f"{e} (workload {ns}/{dep})") from None

    def _incident(self, sub: Submission, agent, ns: str, dep: str, entity: str) -> tuple[dict, str]:
        given = sub.incident.id if sub.incident and sub.incident.id else None
        if given:
            existing = self.harness.memory.get_prediction(given)
            if existing is None:
                raise Refused(f"no incident '{given}'; leave incident.id out to have one created")
            return {**existing, "id": given}, existing.get("failure_type") or "unknown"
        claim_metric = sub.claim.metric if sub.claim else DEFAULT_CLAIM_METRICS[0]
        incident = {
            "id": "ref-" + uuid.uuid4().hex[:12], "source": "agent", "entity_id": entity, "entity_name": dep,
            "entity_type": "service", "deployment": dep, "namespace": ns, "failure_type": "unknown",
            "failure_label": f"submitted by {agent.handle}", "severity": "warning", "confidence": 1.0,
            "time_to_failure": 0, "explanation": (sub.incident.summary if sub.incident else "") or "agent fix",
            "root_cause_attribution": [{"metric": claim_metric, "metric_key": claim_metric, "direction": "up"}],
            "ml_insights": {"causal_chains": []},
        }
        return incident, "unknown"

    def _claim(self, sub: Submission, observable: list[str] | None, incident: dict) -> tuple[Claim, dict]:
        if sub.claim:
            return sub.claim, {}
        rca = (incident.get("root_cause_attribution") or [{}])[0]
        candidates = [rca["metric_key"]] if sub.incident and sub.incident.id and rca.get("metric_key") in TEMPLATES \
            else list(DEFAULT_CLAIM_METRICS)
        metric = next((m for m in candidates if observable is None or m in observable), None)
        if metric is None and observable == []:
            raise Refused("Sniffdog sees no metrics for this workload, so it can't judge a fix yet: "
                          + _no_metrics_advice(self.harness) + ", then submit again.")
        if metric is None:
            raise Refused("no metric to judge this fix on (no error rate or latency data for this workload); "
                          "add a claim naming the metric your fix should move")
        claim = Claim(metric=metric, direction="up" if rca.get("direction") == "down" and sub.incident else "down")
        return claim, {"claim": claim.model_dump()}

    # ── the two gates ────────────────────────────────────────────────────

    def _row(self, sid: str) -> dict:
        row = self.store.get(sid)
        if row is None:
            raise Refused(f"no submission {sid}")
        return row

    async def approve(self, sid: str, by: str) -> dict:
        """Gate 1: a person approves the test. A causal test runs on copies; it never changes the deployment."""
        row = self._row(sid)
        if row["status"] != "awaiting_approval":
            raise Refused(f"submission {sid} is {row['status']}, not awaiting approval")
        before_after = row["verification"] == "canary"
        self.store.update(sid, status="running")
        try:
            report = await self.harness.execute(row["contract_id"], approved_by=by, force_before_after=before_after)
        except Exception:
            self.store.update(sid, status="awaiting_approval")
            raise
        outcome = report.outcome.value if report.outcome else report.status
        touched = before_after and report.outcome is not None and outcome != "blocked"
        update = {"status": outcome}
        if touched:
            update["promotion"] = "applied_as_test"
        self.store.update(sid, **update)
        if outcome in TERMINAL:
            self._notify(sid)
        return {"submission_id": sid, "outcome": outcome,
                "evidence": report.evidence.value if report.evidence else None,
                "detail": report.detail, "production_touched": touched, "verdict": self.view(sid)}

    async def promote(self, sid: str, approved_by: str) -> dict:
        """Gate 2: a person sends a proven fix to production, where it is checked again before/after."""
        row = self._row(sid)
        if row["status"] != "confirmed" or row["verification"] != "causal":
            raise NotPromotable(f"submission {sid} is {row['status']}: only a fix the canary proved can be promoted")
        if row["promotion"]:
            raise NotPromotable(f"submission {sid} was already {row['promotion']}")
        mem = self.harness.memory
        proven = mem.get_attempt(row["contract_id"]).contract
        hook = self._gitops()
        if hook is not None and hook.manages(proven):
            # GitOps owns this workload: production changes through its pull request, not a direct patch
            try:
                pr = await hook.promote(proven)
            except ValueError as exc:
                raise NotPromotable(f"can't open a pull request for this fix: {exc}") from None
            self.store.update(sid, promotion="pr_opened")
            self._notify(sid)
            return {"submission_id": sid, "promotion": "pr_opened", "pull_request": pr.get("url"),
                    "branch": pr.get("branch"), "detail": pr.get("note") or pr.get("url") or "",
                    "production_touched": False, "verdict": self.view(sid)}
        promo =proven.model_copy(update={"id": proven.id + "-p", "rationale": f"promotion of {proven.id}"})
        mem.add_proposed(promo)
        self.store.update(sid, promotion="running", promotion_contract_id=promo.id)
        report = await self.harness.execute(promo.id, approved_by=approved_by, force_before_after=True)
        outcome = report.outcome.value if report.outcome else report.status
        promotion = {"confirmed": "applied", "refuted": "rolled_back", "aborted": "rolled_back"}.get(outcome, "failed")
        self.store.update(sid, promotion=promotion)
        self._notify(sid)
        return {"submission_id": sid, "promotion": promotion, "outcome": outcome, "detail": report.detail,
                "production_touched": promotion in ("applied", "rolled_back"), "verdict": self.view(sid)}

    async def reject(self, sid: str, reason: str, by: str) -> dict:
        """No at either gate: before the test (nothing runs) or after a proven test (production stays as is)."""
        if not reason.strip():
            raise Refused("a reason is required to reject")
        row = self._row(sid)
        if row["status"] == "awaiting_approval":
            from .contract import Evidence, Outcome

            self.harness.memory.record_outcome(row["contract_id"], Outcome.REJECTED, Evidence.HUMAN,
                                               {"detail": f"rejected by {by}: {reason}"})
            self.store.update(sid, status="rejected", reason=f"rejected by {by}: {reason}")
            self._notify(sid)
            return {"submission_id": sid, "status": "rejected", "production_touched": False,
                    "verdict": self.view(sid)}
        if row["status"] == "confirmed":
            return await self.reject_promotion(sid, reason, by)
        raise Refused(f"submission {sid} is {row['status']}: nothing to reject")

    async def reject_promotion(self, sid: str, reason: str, by: str) -> dict:
        row = self._row(sid)
        if row["promotion"]:
            raise NotPromotable(f"submission {sid} was already {row['promotion']}")
        self.store.update(sid, promotion="rejected", reason=f"promotion rejected by {by}: {reason}")
        self._notify(sid)
        return {"submission_id": sid, "promotion": "rejected", "production_touched": False}

    # ── what people and agents see ───────────────────────────────────────

    def view(self, sid: str) -> dict:
        row = self._row(sid)
        return verdict_view(row, self.harness.memory.get_attempt(row["contract_id"]))

    def scorecard(self) -> dict[str, dict]:
        """Per agent: graded trials (the canary verdicts), never the promotions."""
        from .memory import wilson_lower_bound

        cards: dict[str, dict] = {}
        for row in self.store.all():
            c = cards.setdefault(row["agent"], {"trials": 0, "proven": 0, "not_proven": 0, "made_worse": 0,
                                                "couldnt_tell": 0, "blocked": 0, "rejected": 0, "causal_trials": 0,
                                                "before_after_trials": 0, "_effects": [], "last": []})
            key = {"confirmed": "proven", "refuted": "not_proven", "aborted": "made_worse",
                   "inconclusive": "couldnt_tell", "failed_to_apply": "couldnt_tell", "blocked": "blocked",
                   "rejected": "rejected"}.get(row["status"])
            if key:
                c[key] += 1
            view = self.view(row["id"])
            if key in ("proven", "not_proven", "made_worse"):
                c["trials"] += 1
                c["causal_trials" if row["verification"] == "causal" else "before_after_trials"] += 1
                if view["effect_pct"] is not None:
                    c["_effects"].append(view["effect_pct"])
            if len(c["last"]) < 10:
                c["last"].append(view["sentence"])
        for c in cards.values():
            effects = c.pop("_effects")
            c["wilson_lower_bound"] = round(wilson_lower_bound(c["proven"], c["trials"]), 4) if c["trials"] else 0.0
            c["median_effect_pct"] = statistics.median(effects) if effects else None
        return cards

    # ── signed callbacks: delivered in the background, never blocking or failing a verdict ──────────

    def _notify(self, sid: str) -> None:
        row = self.store.get(sid)
        if not row or not row.get("callback_url") or self.workspace is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._deliveries.append(loop.create_task(self._deliver(sid)))

    async def drain(self) -> None:
        """Wait for callbacks in flight (tests, shutdown)."""
        while self._deliveries:
            await self._deliveries.pop()

    async def _deliver(self, sid: str) -> None:
        import httpx

        row = self.store.get(sid)
        body = json.dumps(self.view(sid)).encode()
        secret = self.workspace.agent_secret(row["agent"])
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        client = self._http or httpx.AsyncClient()
        last = ""
        try:
            for attempt in range(1, 4):
                try:
                    r = await client.post(row["callback_url"], content=body, timeout=5.0,
                                          headers={"Content-Type": "application/json", "X-Sniffdog-Signature": sig})
                    if r.status_code < 300:
                        self.store.update(sid, callback_status="delivered")
                        return
                    last = f"HTTP {r.status_code}"
                except Exception as exc:  # noqa: BLE001 - a dead callback never breaks the verdict
                    last = type(exc).__name__
                if attempt < 3:
                    await self._sleep(CALLBACK_BACKOFF[attempt - 1])
            self.store.update(sid, callback_status=f"failed after 3 attempts ({last})")
            logger.warning("referee callback for %s failed: %s", sid, last)
        finally:
            if self._http is None:
                await client.aclose()
