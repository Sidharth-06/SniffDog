"""The fix harness, as two LangGraph graphs.

``plan`` graph   record -> (propose x N, in parallel) -> fence -> persist
``fix`` graph    load -> prepare -> [await_decision] -> (causal canary) -> baseline -> apply
                 -> observe <-> wait -> (rollback) -> finish
``causal canary`` canary_start -> canary_observe <-> canary_wait -> canary_end
                 Treatment and control arms (clone Deployments) serve the same traffic; an
                 anytime-valid sequential test decides. Only a causally confirmed fix is promoted
                 to the real workload, which is then checked before/after as usual. A refuted fix
                 never touches the original Deployment (see ``causal.py``).

The fix graph runs with a durable checkpointer (``durability="sync"``), which buys
three safety properties a hand-rolled loop does not have:

* approval is a persisted breakpoint: a pending decision survives a restart;
* the pre-change snapshots are checkpointed *before* anything is applied, so a
  crash mid-canary can be rolled back on the next start (``recover_inflight``);
* ``apply`` derives absolute targets from the snapshot, so re-running it is idempotent.

Invariants (kept from the original loop and covered by tests): no change is
applied unless the telemetry that would prove it wrong is observable, and no
change survives its own refutation.

Approval uses a static breakpoint (``interrupt_before``) plus ``aupdate_state``, and events
travel inside checkpointed state. (Written when the project targeted Python 3.10, where
LangGraph's ``interrupt()`` was unavailable in async graphs; it is kept because it is explicit
and checkpoint-friendly. The project now requires 3.11.)
"""

from __future__ import annotations

import asyncio
import logging
import operator
import sys
import time
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Annotated, Any, Awaitable, Callable, Protocol, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from .causal import (
    CONFIRMED,
    HARM,
    REFUTED,
    CausalConfig,
    add_pair,
    choose_design,
    describe,
    judge,
    mechanical_metrics,
    new_series,
    treatment_aborts,
)
from .contract import (
    AUTOMATABLE_KINDS,
    ActionKind,
    Evidence,
    FixContract,
    Outcome,
    holds,
)
from .executors import Executor
from .memory import FixMemory, RecalledFix
from .metrics import MetricSource
from .policy import AutonomyPolicy, Policy
from .proposers import Proposal, ProposalContext, Proposer, deployment_name, incident_namespace
from .model import runbooks_for, sanitize_log_lines
from .signature import IncidentSignature

logger = logging.getLogger(__name__)

EventSink = Callable[[dict], None]


class HarnessHook(Protocol):
    """Side-effects around a fix that the harness itself stays ignorant of (GitOps, ticketing, ...)."""

    async def before_apply(self, contract: FixContract) -> str | None:
        """Called before the real workload is changed; a returned reason blocks the change."""

    async def after_verdict(self, contract: FixContract, outcome: Outcome, evidence: Evidence,
                            detail: str) -> dict | None:
        """Called once the outcome is recorded; may return an event dict to emit ({type, content, ...})."""
_MAX_TIMELINE = 120
AWAITING = "await_decision"


class HarnessError(Exception):
    pass


class NotRunnable(HarnessError):
    pass


class NoExecutor(HarnessError):
    pass


@dataclass
class Plan:
    incident_id: str
    signature: IncidentSignature
    recalled: list[RecalledFix]
    proposals: list[Proposal]
    suppressed: list[dict] = field(default_factory=list)
    blocked: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    recurred_attempts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "incident_id": self.incident_id,
            "signature": {
                "failure_type": self.signature.failure_type,
                "entity_type": self.signature.entity_type,
                "entity_name": self.signature.entity_name,
                "metrics": sorted(self.signature.metrics),
                "causal": sorted(self.signature.causal),
            },
            "recalled": [r.to_dict() for r in self.recalled],
            "proposals": [p.to_dict() for p in self.proposals],
            "suppressed": self.suppressed,
            "blocked": self.blocked,
            "notes": self.notes,
            "recurred_attempts": self.recurred_attempts,
        }


@dataclass
class RunReport:
    contract_id: str
    outcome: Outcome | None  # None for a dry run or while awaiting approval
    evidence: Evidence | None
    executor: str
    detail: str = ""
    status: str = "finished"  # finished | awaiting_approval | dry_run | held
    reasons: list[str] = field(default_factory=list)  # why approval is needed
    baselines: dict = field(default_factory=dict)
    timeline: list[dict] = field(default_factory=list)
    rollbacks: list[str] = field(default_factory=list)
    next_candidates: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "contract_id": self.contract_id,
            "status": self.status,
            "outcome": self.outcome.value if self.outcome else None,
            "evidence": self.evidence.value if self.evidence else None,
            "executor": self.executor,
            "detail": self.detail,
            "reasons": self.reasons,
            "baselines": self.baselines,
            "timeline": self.timeline,
            "rollbacks": self.rollbacks,
            "next_candidates": self.next_candidates,
        }


# ── graph states ─────────────────────────────────────────────────────────────

class _PlanState(TypedDict, total=False):
    prediction: dict
    ctx: ProposalContext
    recurred: list[str]
    candidates: Annotated[list, operator.add]
    notes: Annotated[list, operator.add]
    events: Annotated[list, operator.add]
    kept: list
    blocked: list
    suppressed: list
    plan: Plan


class _FixState(TypedDict, total=False):
    contract_id: str
    approved_by: str | None
    dry_run_only: bool
    force_before_after: bool
    contract: dict
    evidence: str
    snapshots: dict  # str(action index) -> executor snapshot
    baselines: dict
    needs_human: bool
    decision_reasons: list
    rejected: str | None
    rejected_by: str | None
    applied: list
    failed_index: int | None
    t0: float
    exp: list
    timeline: Annotated[list, operator.add]
    events: Annotated[list, operator.add]
    outcome: str | None
    detail: str
    rollbacks: list
    result: str  # "" | recorded | held | dry_run
    next_candidates: list
    # causal canary
    design: str | None  # causal.TWO_ARM | causal.FRESH_VS_AGED | None (before/after only)
    claimed: bool
    arms: dict
    canary_t0: float
    canary_ready_at: float | None
    series: dict  # expectation index -> causal.new_series() accumulator
    causal: dict  # metric -> latest causal.Judgement as a dict
    canary_verdict: str | None
    causal_detail: str
    causal_confirmed: bool
    arms_deleted: bool


EXPLORE_TRIALS = 3  # below this many real tests, a fix class is still worth exploring


def learn_order(proposals: list, recalled: dict) -> list:
    """Rank proposals so Sniffdog learns which fixes work, on the go, from every verdict.

    The ranking exploits: the best cautious estimate (the Wilson lower bound of "it held") leads. It also explores,
    deterministically and in the open: a fix class with fewer than EXPLORE_TRIALS real tests whose optimistic
    estimate beats the leader's cautious one goes second, labelled as worth testing. It never goes first, so a
    person always sees the proven option on top, and every verdict moves both bounds. SNIFFDOG_EXPLORE=off keeps the
    ranking purely by evidence. Each proposal also says, in one line, why it is where it is."""
    import os

    if not proposals:
        return proposals
    for p in proposals:
        rec = recalled.get(p.contract.fix_class)
        if rec and rec.attempts:
            why = (f"tested {rec.attempts} time{'s' if rec.attempts != 1 else ''} on similar incidents: "
                   f"{rec.confirmed} held" + (f", {rec.refuted} refuted" if rec.refuted else "")
                   + (f", {rec.aborted} made worse" if rec.aborted else ""))
        else:
            why = "not tested on a similar incident yet"
        if why not in p.reasons:
            p.reasons = [why, *p.reasons]
    if os.getenv("SNIFFDOG_EXPLORE", "").strip().lower() in ("off", "0", "no", "false") or len(proposals) < 3:
        return proposals
    leader = proposals[0]
    best = leader.score
    pick = None
    for p in proposals[2:]:  # the current second place stays where it is unless something better is unexplored
        rec = recalled.get(p.contract.fix_class)
        trials = rec.attempts if rec else 0
        upper = rec.upper if rec else 1.0
        if trials < EXPLORE_TRIALS and upper > best and (pick is None or upper > pick[1]):
            pick = (p, upper, trials)
    if pick is None:
        return proposals
    p, upper, trials = pick
    p.reasons = [f"worth testing: with only {trials} test{'s' if trials != 1 else ''} so far it could still beat "
                 "the first choice", *p.reasons]
    rest = [x for x in proposals if x is not p]
    return [rest[0], p, *rest[1:]]


def _ev(kind: str, content: str, **metadata) -> dict:
    return {"type": kind, "content": content, "metadata": metadata}


class FixHarness:
    def __init__(
        self,
        memory: FixMemory,
        proposers: list[Proposer],
        metrics: MetricSource,
        executor: Executor | None = None,
        *,
        policy: Policy | None = None,
        autonomy: AutonomyPolicy | None = None,
        namespace: str = "default",
        poll_interval: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        checkpoint_path: str | None = None,
        runbooks: list[dict] | None = None,
        causal: CausalConfig | None = CausalConfig(),
    ) -> None:
        self.runbooks = runbooks or []  # catalogue shown to the model as context
        self.causal = causal  # None: before/after verification only
        self.hooks: list[HarnessHook] = []  # lifecycle side-effects, e.g. gitops.GitOpsHook
        self.memory = memory
        self.proposers = proposers
        self.metrics = metrics
        self.executor = executor
        self.policy = policy or Policy()
        self.autonomy = autonomy or AutonomyPolicy()
        self.namespace = namespace
        self.poll_interval = poll_interval
        self._clock = clock
        self._sleep = sleep
        self._checkpoint_path = checkpoint_path
        self._subscribers: list[EventSink] = []
        self._stack: AsyncExitStack | None = None
        self._plan_graph = None
        self._fix_graph = None
        self._start_lock: asyncio.Lock | None = None

    # ── lifecycle ────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Open the checkpointer and compile the graphs (idempotent, called lazily)."""
        if self._start_lock is None:  # created lazily so it binds to the running loop
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if self._fix_graph is not None:
                return
            stack = AsyncExitStack()
            if self._checkpoint_path and self._checkpoint_path.startswith(("postgres://", "postgresql://")):
                # Several API replicas need a shared store; requires langgraph-checkpoint-postgres.
                if sys.platform == "win32" and isinstance(asyncio.get_running_loop(), getattr(
                        asyncio, "ProactorEventLoop", ())):
                    raise HarnessError(
                        "A postgresql:// checkpoint store cannot run on Windows' default ProactorEventLoop "
                        "(psycopg async limitation). Run the API on Linux/Docker, or use a SQLite path."
                    )
                from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

                saver = await stack.enter_async_context(AsyncPostgresSaver.from_conn_string(self._checkpoint_path))
                await saver.setup()
            elif self._checkpoint_path:
                from pathlib import Path

                from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

                Path(self._checkpoint_path).parent.mkdir(parents=True, exist_ok=True)
                saver = await stack.enter_async_context(AsyncSqliteSaver.from_conn_string(self._checkpoint_path))
            else:
                saver = InMemorySaver()  # not durable: pending approvals and crash recovery need a path
            self._stack = stack
            self._plan_graph = self._build_plan_graph()
            self._fix_graph = self._build_fix_graph(saver)

    async def aclose(self) -> None:
        if self._stack is not None:
            await self._stack.aclose()
        self._stack, self._plan_graph, self._fix_graph = None, None, None
        closer = getattr(self.metrics, "aclose", None)
        if closer:
            await closer()

    # ── events ───────────────────────────────────────────────────────────

    def subscribe(self, sink: EventSink) -> None:
        self._subscribers.append(sink)

    def _dispatch(self, event: dict) -> None:
        event = {**event, "timestamp": datetime.now(timezone.utc).isoformat()}
        for sink in list(self._subscribers):
            try:
                sink(event)
            except Exception:  # a broken subscriber must never break a fix
                logger.exception("harness event sink failed")

    def _emit(self, kind: str, content: str, **metadata) -> None:
        self._dispatch(_ev(kind, content, **metadata))

    async def _stream(self, graph, inputs, config) -> None:
        """Run a graph to completion or breakpoint, forwarding events as nodes finish."""
        async for _mode, chunk in graph.astream(inputs, config, stream_mode=["updates"], durability="sync"):
            for update in (chunk or {}).values():
                for event in (update or {}).get("events", []) if isinstance(update, dict) else []:
                    self._dispatch(event)

    # ══════════════════════════════════════════════════════════════════════
    # plan graph
    # ══════════════════════════════════════════════════════════════════════

    def _build_plan_graph(self):
        g = StateGraph(_PlanState)
        g.add_node("record", self._p_record)
        g.add_node("propose", self._p_propose)
        g.add_node("fence", self._p_fence)
        g.add_node("persist", self._p_persist)
        g.add_edge(START, "record")
        g.add_conditional_edges("record", self._p_fan_out, ["propose", "fence"])
        g.add_edge("propose", "fence")
        g.add_edge("fence", "persist")
        g.add_edge("persist", END)
        return g.compile(name="sniffdog-plan")

    async def _observable(self, entity: str) -> list[str] | None:
        """Metrics with live data for the entity (None = unknown). Sources may list asynchronously."""
        alister = getattr(self.metrics, "alist_metrics", None)
        if alister:
            return await alister(entity)
        lister = getattr(self.metrics, "list_metrics", None)
        return lister(entity) if lister else None

    async def _p_record(self, s: _PlanState) -> dict:
        prediction = s["prediction"]
        incident_id = prediction.get("id") or ""
        if not incident_id:
            raise HarnessError("prediction has no id")
        signature, recurred = self.memory.record_incident(prediction)
        entity_id = prediction.get("entity_id", "")
        recalled = self.memory.recall(signature, exclude_incident=incident_id)
        events = [_ev(
            "recall",
            f"recalled {len(recalled)} fix class(es) from similar incidents"
            if recalled else "no similar incidents with recorded outcomes",
            incident_id=incident_id, fix_classes=[r.fix_class for r in recalled],
        )]
        notes: list[str] = []
        if recurred:
            note = f"{len(recurred)} earlier fix(es) did not hold: this incident recurred on the same workload"
            notes.append(note)
            events.insert(0, _ev("recurrence", note, incident_id=incident_id, attempts=recurred))
        ctx = ProposalContext(
            prediction=prediction,
            signature=signature,
            recalled=recalled,
            incident_id=incident_id,
            entity_id=entity_id,
            namespace=incident_namespace(prediction, self.namespace),
            deployment=deployment_name(prediction),
            observable_metrics=await self._observable(entity_id),
            memory=self.memory,
            runbooks=runbooks_for(self.runbooks, signature.failure_type, (prediction.get("entity_type") or "").lower()),
            recent_logs=sanitize_log_lines(prediction.get("recent_logs")),
        )
        return {"ctx": ctx, "recurred": recurred, "notes": notes, "events": events}

    def _p_fan_out(self, s: _PlanState):
        if not self.proposers:
            return "fence"
        return [Send("propose", {"idx": i, "ctx": s["ctx"]}) for i in range(len(self.proposers))]

    async def _p_propose(self, payload: dict) -> dict:
        proposer = self.proposers[payload["idx"]]
        try:
            return {"candidates": await proposer.propose(payload["ctx"])}
        except Exception as exc:
            logger.warning("proposer %s failed: %s", proposer.name, exc)
            return {"notes": [f"{proposer.name} proposer failed: {exc}"]}

    async def _p_fence(self, s: _PlanState) -> dict:
        ctx: ProposalContext = s["ctx"]
        by_class = {r.fix_class: r for r in ctx.recalled}
        kept: dict[str, Proposal] = {}
        blocked: list[dict] = []
        suppressed: list[dict] = []
        cache: dict[str, list[str] | None] = {ctx.entity_id: ctx.observable_metrics}

        for pr in s.get("candidates", []):
            c = pr.contract
            problems = self.policy.violations(c, allowed_targets={ctx.deployment})
            for ent, metric in c.observed_metrics():
                if ent not in cache:
                    cache[ent] = await self._observable(ent)
                known = cache[ent]
                if known is not None and metric not in known:
                    problems.append(f"metric '{metric}' is not observed for '{ent}': fix would be unverifiable")
            if problems:
                blocked.append({"contract": c.model_dump(mode="json"), "reasons": problems})
                continue
            rec = by_class.get(c.fix_class)
            if rec and rec.suppressed:
                suppressed.append({
                    "fix_class": c.fix_class,
                    "reason": f"tried {rec.attempts}x on similar incidents and never confirmed "
                              f"({rec.refuted} refuted, {rec.aborted} aborted)",
                })
                continue
            pr.score = self._blend(pr, rec)
            other = kept.get(c.fix_class)
            if other is None:
                kept[c.fix_class] = pr
                continue
            # Same fix class from two sources: keep one, prefer the memory-proven contract, merge the why.
            winner, loser = (pr, other) if pr.score > other.score else (other, pr)
            if loser.contract.source == "memory" and winner.contract.source != "memory":
                winner, loser = loser, winner
            winner.score = max(winner.score, loser.score)
            winner.reasons = winner.reasons + [r for r in loser.reasons if r not in winner.reasons]
            kept[c.fix_class] = winner
        return {"kept": list(kept.values()), "blocked": blocked, "suppressed": suppressed}

    async def _p_persist(self, s: _PlanState) -> dict:
        ctx: ProposalContext = s["ctx"]
        proposals = learn_order(sorted(s.get("kept", []), key=lambda p: p.score, reverse=True),
                                {r.fix_class: r for r in ctx.recalled})
        # Keep the exact prompt a model would have seen, so real outcomes can later be exported
        # as faithful training examples.
        from .model import ModelRequest, build_user_message

        context = build_user_message(ModelRequest(
            prediction=ctx.prediction, namespace=ctx.namespace, deployment=ctx.deployment,
            observable_metrics=ctx.observable_metrics or [], memory=[r.to_dict() for r in ctx.recalled],
            runbooks=ctx.runbooks, recent_logs=ctx.recent_logs,
        ))
        for pr in proposals:
            pr.backtest = self.memory.backtest(ctx.signature, pr.contract.fix_class)
            pr.autonomy = self.autonomy.decide(pr.contract, self.memory.class_stats(pr.contract.fix_class))
            self.memory.add_proposed(pr.contract)
            self.memory.annotate(pr.contract.id, "plan_context", context)
        plan = Plan(
            ctx.incident_id, ctx.signature, ctx.recalled, proposals,
            s.get("suppressed", []), s.get("blocked", []), s.get("notes", []), s.get("recurred", []),
        )
        event = _ev(
            "plan",
            f"{len(proposals)} proposal(s), {len(plan.blocked)} blocked, {len(plan.suppressed)} suppressed",
            incident_id=ctx.incident_id, contracts=[p.contract.id for p in proposals],
        )
        return {"plan": plan, "events": [event]}

    @staticmethod
    def _blend(pr: Proposal, rec: RecalledFix | None) -> float:
        """Prior from the proposer, pulled toward empirical evidence as it accumulates."""
        if pr.contract.source == "memory" or rec is None or rec.attempts == 0:
            return pr.score
        if rec.attempts >= 3:
            return rec.score
        return round(0.5 * pr.score + 0.5 * rec.score, 4)

    async def plan(self, prediction: dict) -> Plan:
        await self.start()
        if not prediction.get("id"):
            raise HarnessError("prediction has no id")
        result: dict[str, Any] = {}
        async for _mode, chunk in self._plan_graph.astream(
            {"prediction": prediction}, stream_mode=["updates"]
        ):
            for update in (chunk or {}).values():
                if not isinstance(update, dict):
                    continue
                for event in update.get("events", []):
                    self._dispatch(event)
                if "plan" in update:
                    result["plan"] = update["plan"]
        return result["plan"]

    # ══════════════════════════════════════════════════════════════════════
    # fix graph
    # ══════════════════════════════════════════════════════════════════════

    def _build_fix_graph(self, saver):
        g = StateGraph(_FixState)
        for name, fn in [
            ("load", self._f_load), ("prepare", self._f_prepare), (AWAITING, self._f_await),
            ("baseline", self._f_baseline), ("apply", self._f_apply), ("observe", self._f_observe),
            ("wait", self._f_wait), ("rollback", self._f_rollback), ("finish", self._f_finish),
            ("canary_start", self._f_canary_start), ("canary_observe", self._f_canary_observe),
            ("canary_wait", self._f_wait), ("canary_end", self._f_canary_end),
        ]:
            g.add_node(name, fn)
        g.add_edge(START, "load")
        g.add_conditional_edges("load", lambda s: "finish" if s.get("outcome") else "prepare", ["finish", "prepare"])
        g.add_conditional_edges("prepare", self._r_after_prepare, ["finish", AWAITING, "canary_start", "baseline"])
        g.add_conditional_edges(AWAITING, self._r_after_decision, ["finish", AWAITING, "canary_start", "baseline"])
        g.add_conditional_edges("canary_start", lambda s: "canary_observe" if s.get("arms") else "finish",
                                ["canary_observe", "finish"])
        g.add_conditional_edges("canary_observe", lambda s: "canary_end" if s.get("canary_verdict") else "canary_wait",
                                ["canary_end", "canary_wait"])
        g.add_edge("canary_wait", "canary_observe")
        g.add_conditional_edges("canary_end", lambda s: "finish" if s.get("outcome") else "baseline",
                                ["finish", "baseline"])
        g.add_conditional_edges("baseline", lambda s: "finish" if s.get("result") else "apply", ["finish", "apply"])
        g.add_conditional_edges("apply", self._r_after_apply, ["finish", "rollback", "observe"])
        g.add_conditional_edges("observe", self._r_after_observe, ["wait", "rollback", "finish"])
        g.add_edge("wait", "observe")
        g.add_edge("rollback", "finish")
        g.add_edge("finish", END)
        # The breakpoint is the human gate: state is checkpointed, then the run pauses until
        # `decide()` injects the decision with aupdate_state(as_node=...).
        return g.compile(checkpointer=saver, interrupt_before=[AWAITING], name="sniffdog-fix")

    # routing ----------------------------------------------------------------

    @staticmethod
    def _go(s: _FixState) -> str:
        """First step once a contract may run: the causal canary when one applies, else before/after."""
        return "canary_start" if s.get("design") else "baseline"

    @classmethod
    def _r_after_prepare(cls, s: _FixState) -> str:
        if s.get("outcome") or s.get("result"):
            return "finish"
        return AWAITING if s.get("needs_human") and not s.get("approved_by") else cls._go(s)

    @classmethod
    def _r_after_decision(cls, s: _FixState) -> str:
        if s.get("rejected"):
            return "finish"
        return cls._go(s) if s.get("approved_by") else AWAITING  # resumed without a decision: pause again

    @staticmethod
    def _r_after_apply(s: _FixState) -> str:
        if s.get("result"):  # claim lost: nothing was applied by this run, nothing to roll back
            return "finish"
        return "rollback" if s.get("outcome") else "observe"

    @staticmethod
    def _r_after_observe(s: _FixState) -> str:
        if not s.get("outcome"):
            return "wait"
        return "finish" if s["outcome"] == Outcome.CONFIRMED.value else "rollback"

    # nodes ------------------------------------------------------------------

    async def _f_load(self, s: _FixState) -> dict:
        att = self.memory.get_attempt(s["contract_id"])
        if att is None:
            raise NotRunnable(f"unknown contract {s['contract_id']}")
        contract = att.contract
        evidence = Evidence.SIMULATED if self.executor.simulated else Evidence.CANARY  # type: ignore[union-attr]
        prediction = self.memory.get_prediction(contract.incident_id)
        allowed = {deployment_name(prediction)} if prediction else None
        problems = self.policy.violations(contract, allowed_targets=allowed)
        if contract.needs_human_step:
            problems.append("contains a manual step the harness will not execute")
        update: dict = {"contract": contract.model_dump(mode="json"), "evidence": evidence.value}
        if problems:
            update.update(outcome=Outcome.BLOCKED.value, detail="; ".join(problems))
        return update

    async def _f_prepare(self, s: _FixState) -> dict:
        """Read-only: snapshot targets, server-side dry-run, decide whether a human is needed."""
        contract = FixContract.model_validate(s["contract"])
        ex = self.executor
        snapshots: dict[str, dict] = {}
        events: list[dict] = []
        for i, a in enumerate(contract.actions):
            if a.kind not in AUTOMATABLE_KINDS:
                continue
            try:
                snapshots[str(i)] = await ex.snapshot(a)  # type: ignore[union-attr]
            except Exception as exc:
                return {"result": "held", "detail": f"cannot snapshot target: {exc}"}
        for i, snap in snapshots.items():
            a = contract.actions[int(i)]
            res = await ex.dry_run(a, snap)  # type: ignore[union-attr]
            events.append(_ev("dry_run", res.detail, contract_id=contract.id, ok=res.ok, action=a.kind.value))
            if not res.ok:
                if s.get("dry_run_only"):
                    return {"result": "dry_run", "detail": f"dry-run failed: {res.detail}", "events": events}
                return {"outcome": Outcome.FAILED_TO_APPLY.value, "detail": f"dry-run failed: {res.detail}",
                        "events": events}
        # The undo path is verified *before* acting: an unverifiable rollback means no change.
        for i, snap in snapshots.items():
            a = contract.actions[int(i)]
            undo = await ex.dry_run_rollback(a, snap)  # type: ignore[union-attr]
            events.append(_ev("dry_run_rollback", undo.detail, contract_id=contract.id, ok=undo.ok,
                              action=a.kind.value))
            if not undo.ok:
                return {"result": "held", "detail": f"undo path not verifiable: {undo.detail}", "events": events}
        if s.get("force_before_after"):
            design, note = None, "verification: before/after (opted in: this test changes production)"
        else:
            design, note = await self._choose_design(contract, snapshots)
        events.append(_ev("verification", note, contract_id=contract.id, design=design))
        if contract.source == "agent" and design is None and not s.get("force_before_after")                 and not s.get("dry_run_only"):
            # another agent's fix is only ever tested on a copy; production is not the test bench
            return {"outcome": Outcome.BLOCKED.value, "events": events,
                    "detail": "can't test this safely on a copy: "
                              f"{note.removeprefix('verification: before/after (').removesuffix(')')}. "
                              "Production was not touched."}
        if s.get("dry_run_only"):
            return {"result": "dry_run", "detail": f"dry-run passed (change and rollback); {note}; nothing applied",
                    "snapshots": snapshots, "events": events}

        update: dict = {"snapshots": snapshots, "events": events, "design": design}
        if not s.get("approved_by"):
            decision = self.autonomy.decide(contract, self.memory.class_stats(contract.fix_class))
            if decision.earned and contract.source != "agent":  # another agent's fix always needs a person
                update["approved_by"] = "autonomy:canary_auto"
            else:
                update.update(needs_human=True, decision_reasons=decision.reasons)
                self.memory.annotate(contract.id, "awaiting_approval", decision.reasons)  # visible to the tracker
                events.append(_ev(
                    "awaiting_approval",
                    f"{contract.summary()} - awaiting human approval ({'; '.join(decision.reasons)})",
                    contract_id=contract.id, incident_id=contract.incident_id, fix_class=contract.fix_class,
                ))
        return update

    async def _choose_design(self, contract: FixContract, snapshots: dict) -> tuple[str | None, str]:
        """(design, human-readable note). Falls back to before/after, saying why, whenever a controlled
        canary cannot be run or measured; it never silently claims more evidence than it has."""
        ex = self.executor
        if self.causal is None or not hasattr(ex, "create_arms") or not hasattr(ex, "clone_blockers"):
            return None, "verification: before/after (causal canary disabled or unsupported by the executor)"
        design = choose_design(contract)
        if design is None:
            return None, ("verification: before/after (a capacity change alters every pod's load, so it cannot "
                          "be split between treatment and control)")
        if any(e.entity_id not in (None, contract.entity_id) for e in contract.expectations):
            return None, "verification: before/after (an expectation is on another workload; arms cannot isolate it)"
        source = next(a for a in contract.actions if a.kind in AUTOMATABLE_KINDS)
        probe = ex.arm_entity(source.namespace, source.target)  # type: ignore[union-attr]
        for e in contract.expectations:
            if await self.metrics.read(probe, e.metric) is None:
                return None, (f"verification: before/after (no per-workload telemetry for '{e.metric}' on {probe}; "
                              "a causal canary needs per-arm metrics, e.g. SNIFFDOG_PROMETHEUS_URL)")
        blockers = await ex.clone_blockers(source.namespace, source.target)  # type: ignore[union-attr]
        if blockers:
            return None, (f"verification: before/after (not safe to clone {source.namespace}/{source.target}: "
                          f"{'; '.join(blockers)})")
        check = await ex.dry_run_arms(contract, snapshots, design, replicas=self.causal.replicas)  # type: ignore[union-attr]
        if not check.ok:
            return None, f"verification: before/after ({check.detail})"
        arms = ex.planned_arms(contract, design)  # type: ignore[union-attr]
        return design, (f"verification: causal canary ({design}): {arms['treatment']['name']} (treatment) vs "
                        f"{arms['control']['name']} (control), same traffic; original untouched until proven")

    async def _f_canary_start(self, s: _FixState) -> dict:
        contract = FixContract.model_validate(s["contract"])
        approved_by = s.get("approved_by")
        if not self.memory.claim(contract.id, approved_by):
            return {"result": "held", "detail": "another run already claimed this contract; nothing applied"}
        events = [_ev("approved", f"{contract.summary()} (approved by {approved_by}); starting causal canary",
                      contract_id=contract.id, fix_class=contract.fix_class, incident_id=contract.incident_id)]
        try:
            arms = await self.executor.create_arms(  # type: ignore[union-attr]
                contract, s["snapshots"], s["design"], replicas=self.causal.replicas)  # type: ignore[union-attr]
        except Exception as exc:
            cleanup = await self.executor.delete_arms(  # type: ignore[union-attr]
                self.executor.planned_arms(contract, s["design"]))  # type: ignore[union-attr]
            return {"claimed": True, "outcome": Outcome.FAILED_TO_APPLY.value, "arms_deleted": True,
                    "detail": f"could not create canary arms: {exc}", "rollbacks": cleanup, "events": events}
        events.append(_ev("canary_started", f"causal canary: {arms['treatment']['name']} vs {arms['control']['name']}",
                          contract_id=contract.id, design=s["design"], arms=arms))
        return {"claimed": True, "arms": arms, "canary_t0": self._clock(), "canary_ready_at": None,
                "series": {str(i): new_series() for i in range(len(contract.expectations))}, "events": events}

    async def _f_canary_observe(self, s: _FixState) -> dict:
        """One poll of the controlled canary: readiness, warm-up, then paired samples and a sequential verdict."""
        contract = FixContract.model_validate(s["contract"])
        cfg: CausalConfig = self.causal  # type: ignore[assignment]
        arms, now = s["arms"], self._clock()
        if s.get("canary_ready_at") is None:
            if await self.executor.arms_ready(arms):  # type: ignore[union-attr]
                return {"canary_ready_at": now, "events": [_ev("canary_ready", "canary arms are serving traffic",
                                                                 contract_id=contract.id)]}
            if now - s["canary_t0"] > cfg.ready_timeout_seconds:
                why = getattr(self.executor, "arm_problem", None)
                problem = await why(arms) if why else None
                detail = (f"the fixed copy never started: {problem}" if problem
                          else f"canary arms not ready within {cfg.ready_timeout_seconds:.0f}s")
                return {"canary_verdict": "inconclusive", "detail": detail}
            return {}
        sampling = now - s["canary_ready_at"] - cfg.warmup_seconds
        if sampling < 0:
            return {}

        t_ent, c_ent = arms["treatment"]["entity"], arms["control"]["entity"]
        metrics = list(dict.fromkeys([e.metric for e in contract.expectations] + [a.metric for a in contract.abort_if]))
        t_vals = {m: await self.metrics.read(t_ent, m) for m in metrics}
        c_vals = {m: await self.metrics.read(c_ent, m) for m in metrics}
        tick = ([{"t": round(sampling, 1), "treatment": t_vals, "control": c_vals}]
                if len(s.get("timeline", [])) < _MAX_TIMELINE else [])

        live = [ab for ab in contract.abort_if if sampling >= ab.grace_seconds]
        tripped = treatment_aborts(contract.model_copy(update={"abort_if": live}), t_vals, c_vals)
        if tripped:
            return {"timeline": tick, "canary_verdict": HARM, "detail": f"abort condition tripped: {tripped}"}

        series = {k: dict(v) for k, v in s["series"].items()}
        batch = cfg.batch_size(self.poll_interval)
        judgements = {}
        for i, e in enumerate(contract.expectations):
            t, c = t_vals.get(e.metric), c_vals.get(e.metric)
            if t is not None and c is not None:
                add_pair(series[str(i)], t, c, batch)
            judgements[e.metric] = judge(series[str(i)], e.comparator, e.value, cfg)
        update: dict = {"series": series, "timeline": tick,
                        "causal": {m: j.to_dict() for m, j in judgements.items()}}
        summary = "; ".join(describe(m, j, cfg) for m, j in judgements.items())
        decisions = [j.decision for j in judgements.values()]
        sustain = max(e.sustain_seconds for e in contract.expectations)
        deadline = max(e.within_seconds + e.sustain_seconds for e in contract.expectations)
        if HARM in decisions:
            update.update(canary_verdict=HARM, detail=f"treatment is worse than control: {summary}")
        elif all(d == CONFIRMED for d in decisions) and sampling >= sustain:
            update.update(canary_verdict=CONFIRMED, detail=f"causally confirmed: {summary}")
        elif REFUTED in decisions:
            update.update(canary_verdict=REFUTED, detail=f"refuted by the controlled comparison: {summary}")
        elif sampling >= deadline:
            no_data = all(series[str(i)]["n_obs"] == 0 for i in range(len(contract.expectations)))
            update.update(canary_verdict="inconclusive", detail=(
                "no paired telemetry from the arms by the deadline" if no_data
                else f"not decisive by the {deadline}s deadline: {summary}"))
        return update

    async def _f_canary_end(self, s: _FixState) -> dict:
        """Remove the arms, then promote a causally confirmed fix or close out the attempt."""
        contract = FixContract.model_validate(s["contract"])
        deleted = await self.executor.delete_arms(s["arms"])  # type: ignore[union-attr]
        events = [_ev("canary_cleanup", d, contract_id=contract.id) for d in deleted]
        verdict, detail = s["canary_verdict"], s.get("detail", "")
        evidence = Evidence.SIMULATED if self.executor.simulated else Evidence.CAUSAL  # type: ignore[union-attr]
        events.append(_ev("canary_verdict", f"{verdict}: {detail}", contract_id=contract.id, verdict=verdict,
                          causal=s.get("causal", {})))
        mechanical = mechanical_metrics(contract)
        if verdict == CONFIRMED and mechanical:
            detail += (f" [caveat: {', '.join(mechanical)} is moved by the change itself (e.g. % of a limit the fix "
                       "raises); restarts or OOM kills are the stronger outcome to predict]")
        update: dict = {"arms_deleted": True, "evidence": evidence.value, "causal_detail": detail,
                        "rollbacks": deleted, "events": events,
                        "causal": {**s.get("causal", {}), "_mechanical": mechanical}}
        if verdict == CONFIRMED and contract.source == "agent":
            # the referee grades the canary; promotion to production is a separate, second approval
            update.update(outcome=Outcome.CONFIRMED.value,
                          detail=f"causal canary: {detail} (the deployment is not changed; promotion needs a second approval)")
            return update
        if verdict == CONFIRMED:
            update["causal_confirmed"] = True  # next: promote to the real workload, then check it before/after
            return update
        outcome = {REFUTED: Outcome.REFUTED, HARM: Outcome.ABORTED}.get(verdict, Outcome.INCONCLUSIVE)
        update.update(outcome=outcome.value, detail=f"causal canary: {detail} (original workload never changed)")
        return update

    async def _f_await(self, s: _FixState) -> dict:
        return {}  # pure breakpoint; the decision arrives through aupdate_state(as_node=AWAITING)

    async def _f_baseline(self, s: _FixState) -> dict:
        """Taken right before apply (not before approval) so a slow human never leaves it stale."""
        contract = FixContract.model_validate(s["contract"])
        baselines: dict[str, float] = {}
        for entity, metric in contract.observed_metrics():
            value = await self.metrics.read(entity, metric)
            if value is None:
                return {"result": "held",
                        "detail": f"no live data for '{metric}' on '{entity}': refusing to apply an unverifiable fix"}
            baselines[f"{entity}|{metric}"] = value
        return {"baselines": baselines}

    async def _f_apply(self, s: _FixState) -> dict:
        contract = FixContract.model_validate(s["contract"])
        ex = self.executor
        approved_by = s.get("approved_by")
        for hook in self.hooks:  # e.g. pause GitOps self-heal so the change is not reverted mid-verification
            reason = await hook.before_apply(contract)
            if reason:
                return {"outcome": Outcome.BLOCKED.value, "detail": f"not applied: {reason}", "applied": []}
        if s.get("claimed"):  # the causal canary already claimed it; this is the promotion
            events = [_ev("promote", f"causally confirmed: applying {contract.summary()} to the workload",
                          contract_id=contract.id, fix_class=contract.fix_class, incident_id=contract.incident_id)]
        # Intent is durable before any change, and exactly one run can win the claim.
        elif not self.memory.claim(contract.id, approved_by):
            return {"result": "held", "detail": "another run already claimed this contract; nothing applied"}
        else:
            events = [_ev("approved", f"{contract.summary()} (approved by {approved_by})", contract_id=contract.id,
                          fix_class=contract.fix_class, incident_id=contract.incident_id)]
        applied: list[int] = []
        for i_str, snap in sorted(s["snapshots"].items(), key=lambda kv: int(kv[0])):
            i, a = int(i_str), contract.actions[int(i_str)]
            res = await ex.apply(a, snap)  # type: ignore[union-attr]
            events.append(_ev("apply", res.detail, contract_id=contract.id, ok=res.ok, action=a.kind.value))
            if not res.ok:
                return {"applied": applied, "failed_index": i, "outcome": Outcome.FAILED_TO_APPLY.value,
                        "detail": res.detail, "events": events}
            applied.append(i)
        for a in contract.actions:
            if a.kind is ActionKind.NOTIFY:
                events.append(_ev("notify", a.description or f"notify {a.target}", contract_id=contract.id,
                                  target=a.target))
        return {
            "applied": applied,
            "t0": self._clock(),
            "exp": [{"since": None, "done": False, "last": None} for _ in contract.expectations],
            "events": events,
        }

    async def _f_observe(self, s: _FixState) -> dict:
        """One verdict poll. State carries the per-expectation progress, so every tick is checkpointed."""
        contract = FixContract.model_validate(s["contract"])
        baselines = s["baselines"]
        exps = contract.expectations
        states = [dict(x) for x in s["exp"]]
        now = self._clock()
        elapsed = now - s["t0"]
        values: dict[str, float | None] = {}
        hard_cap = max(e.within_seconds + e.sustain_seconds for e in exps) + 2 * self.poll_interval

        def ent(entity: str | None) -> str:
            return entity or contract.entity_id

        def tick() -> list[dict]:
            if len(s.get("timeline", [])) >= _MAX_TIMELINE:
                return []
            return [{"t": round(elapsed, 1), "values": dict(values)}]

        for ab in contract.abort_if:
            if elapsed < ab.grace_seconds:
                continue
            v = await self.metrics.read(ent(ab.entity_id), ab.metric)
            values[ab.metric] = v
            if v is not None and holds(ab.comparator, ab.value, v, baselines.get(f"{ent(ab.entity_id)}|{ab.metric}")):
                return {"exp": states, "timeline": tick(), "outcome": Outcome.ABORTED.value,
                        "detail": f"abort condition tripped at {elapsed:.0f}s: {ab.metric}={v:g} "
                                  f"({ab.comparator.value} {ab.value:g})"}

        for e, st in zip(exps, states):
            if st["done"]:
                continue
            v = await self.metrics.read(ent(e.entity_id), e.metric)
            values[e.metric] = v
            st["last"] = v
            if v is not None and holds(e.comparator, e.value, v, baselines.get(f"{ent(e.entity_id)}|{e.metric}")):
                if st["since"] is None:
                    st["since"] = now
                if now - st["since"] >= e.sustain_seconds:
                    st["done"] = True
            else:
                st["since"] = None

        update: dict = {"exp": states, "timeline": tick()}
        if all(st["done"] for st in states):
            update.update(outcome=Outcome.CONFIRMED.value,
                          detail=f"all {len(exps)} expectation(s) held within {elapsed:.0f}s")
            return update
        for e, st in zip(exps, states):
            if not st["done"] and elapsed >= e.within_seconds and st["since"] is None:
                if st["last"] is None:
                    update.update(outcome=Outcome.INCONCLUSIVE.value, detail=(
                        f"no telemetry for '{e.metric}' at the {e.within_seconds}s deadline: cannot conclude"))
                else:
                    update.update(outcome=Outcome.REFUTED.value, detail=(
                        f"'{e.metric}' {e.comparator.value} {e.value:g} not met within {e.within_seconds}s "
                        f"(last value {st['last']:g})"))
                return update
        if elapsed > hard_cap:
            update.update(outcome=Outcome.INCONCLUSIVE.value, detail=f"observation exceeded its {hard_cap:.0f}s cap")
        return update

    async def _f_wait(self, s: _FixState) -> dict:
        await self._sleep(self.poll_interval)
        return {}

    async def _f_rollback(self, s: _FixState) -> dict:
        contract = FixContract.model_validate(s["contract"])
        targets = list(s.get("applied", []))
        if s.get("failed_index") is not None:
            targets.append(s["failed_index"])  # a failed apply may still have partly landed
        out, events = await self._rollback_actions(contract, targets, s["snapshots"])
        return {"rollbacks": out, "events": events}

    async def _rollback_actions(
        self, contract: FixContract, indices: list[int], snapshots: dict
    ) -> tuple[list[str], list[dict]]:
        out: list[str] = []
        events: list[dict] = []
        for i in reversed(indices):
            a = contract.actions[i]
            try:
                res = await self.executor.rollback(a, snapshots[str(i)])  # type: ignore[union-attr]
                out.append(res.detail)
                events.append(_ev("rollback", res.detail, contract_id=contract.id, ok=res.ok, action=a.kind.value))
            except Exception as exc:
                out.append(f"rollback of {a.kind.value} raised: {exc}")
                logger.exception("rollback failed for %s", contract.id)
        return out, events

    async def _f_finish(self, s: _FixState) -> dict:
        contract = FixContract.model_validate(s["contract"])
        result = s.get("result", "")
        detail = s.get("detail", "")
        if result == "held":  # temporary blocker: nothing applied, proposal stays available
            self.memory.annotate(contract.id, "held", detail)
            return {"events": [_ev("held", detail, contract_id=contract.id, incident_id=contract.incident_id)]}
        if result == "dry_run":
            self.memory.annotate(contract.id, "dry_run", {"ok": detail.startswith("dry-run passed"), "detail": detail})
            return {}

        if s.get("rejected"):
            outcome, detail = Outcome.REJECTED, f"rejected by {s.get('rejected_by') or 'a human'}: {s['rejected']}"
        else:
            outcome = Outcome(s["outcome"])
        if s.get("causal_confirmed"):  # both stages: the controlled comparison, then the full rollout
            detail = f"causal canary: {s.get('causal_detail', '')}; promoted, then {detail}"
        evidence = Evidence(s["evidence"])
        self._record(contract, outcome, evidence, detail, baselines=s.get("baselines"),
                     timeline=s.get("timeline"), rollbacks=s.get("rollbacks"), approved_by=s.get("approved_by"),
                     causal=s.get("causal"))
        events = [self._verdict_event(contract, outcome, evidence, detail)]
        for hook in self.hooks:  # e.g. open a GitOps PR for a confirmed fix, or restore self-heal
            try:
                note = await hook.after_verdict(contract, outcome, evidence, detail)
                if note:
                    events.append(_ev(note.get("type", "hook"), note.get("content", ""), contract_id=contract.id,
                                      **{k: v for k, v in note.items() if k not in ("type", "content")}))
            except Exception:  # a failed side-effect must never lose the verdict
                logger.exception("after_verdict hook %r failed for %s", hook, contract.id)
        update: dict = {"result": "recorded", "detail": detail, "events": events}
        if outcome is not Outcome.CONFIRMED:
            update["next_candidates"] = [
                a.contract.id for a in self.memory.attempts_for_incident(contract.incident_id)
                if a.status == "proposed" and a.contract.id != contract.id
            ]
        return update

    # helpers ----------------------------------------------------------------

    def _record(self, contract, outcome, evidence, detail, *, baselines=None, timeline=None, rollbacks=None,
                approved_by=None, causal=None) -> None:
        record = {"detail": detail, "baselines": baselines or {}, "timeline": timeline or [],
                  "rollbacks": rollbacks or []}
        if causal:
            record["causal"] = causal  # effect sizes and confidence bounds per metric
        self.memory.record_outcome(contract.id, outcome, evidence, record, approved_by=approved_by)

    @staticmethod
    def _verdict_event(contract, outcome, evidence, detail) -> dict:
        return _ev(
            "verdict", f"{outcome.value}: {detail}",
            contract_id=contract.id, incident_id=contract.incident_id, outcome=outcome.value,
            evidence=evidence.value, fix_class=contract.fix_class, source=contract.source,
            source_ref=contract.source_ref,
        )

    def _recursion_limit(self, contract: FixContract) -> int:
        longest = max(e.within_seconds + e.sustain_seconds for e in contract.expectations)
        if self.causal is not None:  # the canary phase polls too: readiness, warm-up, then its own deadline
            longest += longest + self.causal.ready_timeout_seconds + self.causal.warmup_seconds
        ticks = int(longest / max(self.poll_interval, 0.001)) + 3
        return 2 * ticks + 60  # LangGraph's default of 25 steps would kill a long observation

    @staticmethod
    def _config(thread_id: str, limit: int = 100) -> dict:
        return {"configurable": {"thread_id": thread_id}, "recursion_limit": limit}

    # ── public execution API ─────────────────────────────────────────────

    async def execute(
        self, contract_id: str, *, approved_by: str | None = None, dry_run_only: bool = False,
        force_before_after: bool = False,
    ) -> RunReport:
        """Run a contract.

        Returns ``status="awaiting_approval"`` (and persists the pause) when a human must decide;
        call :meth:`decide`, or ``execute`` again with ``approved_by``, to continue.
        """
        await self.start()
        if self.executor is None:
            raise NoExecutor("no executor configured: plan-only mode")
        att = self.memory.get_attempt(contract_id)
        if att is None:
            raise NotRunnable(f"unknown contract {contract_id}")

        if dry_run_only:
            thread = f"{contract_id}:dry-{uuid.uuid4().hex[:8]}"  # own thread: no state leaks into the real run
        else:
            thread = f"{contract_id}:run"
            state = await self._fix_graph.aget_state(self._config(thread))
            if state.values:
                if state.next:  # paused at the approval breakpoint
                    if approved_by:
                        return await self.decide(contract_id, approved_by=approved_by)
                    return self._report(state)
                if att.status != "proposed":
                    raise NotRunnable(f"contract {contract_id} already ran")
                # the earlier run ended without applying anything (held for lack of telemetry, blocked by
                # policy): nothing happened, so the contract may be tried again from a clean thread
                await self._fix_graph.checkpointer.adelete_thread(thread)
            if att.status != "proposed":
                raise NotRunnable(f"contract {contract_id} is already {att.status}")

        inputs = {"contract_id": contract_id, "approved_by": approved_by, "dry_run_only": dry_run_only,
                  "force_before_after": force_before_after}
        return await self._drive(inputs, thread, limit=self._recursion_limit(att.contract))

    async def decide(
        self,
        contract_id: str,
        *,
        approved_by: str | None = None,
        reject_reason: str | None = None,
        decided_by: str | None = None,
    ) -> RunReport:
        """Resolve a paused contract: approve (continue to canary) or reject (recorded, never applied)."""
        await self.start()
        thread = f"{contract_id}:run"
        config = self._config(thread)
        state = await self._fix_graph.aget_state(config)
        if not state.next:
            raise NotRunnable(f"contract {contract_id} has no pending decision")
        if bool(approved_by) == bool(reject_reason):
            raise HarnessError("provide exactly one of approved_by or reject_reason")
        values = (
            {"approved_by": approved_by} if approved_by
            else {"rejected": reject_reason, "rejected_by": decided_by}
        )
        await self._fix_graph.aupdate_state(config, values, as_node=AWAITING)
        att = self.memory.get_attempt(contract_id)
        return await self._drive(None, thread, limit=self._recursion_limit(att.contract))  # type: ignore[union-attr]

    async def pending_decision(self, contract_id: str) -> dict | None:
        """Why this contract is waiting on a human, or None."""
        await self.start()
        state = await self._fix_graph.aget_state(self._config(f"{contract_id}:run"))
        if not state.next:
            return None
        return {"reasons": state.values.get("decision_reasons", []), "contract": state.values.get("contract")}

    async def _drive(self, inputs: dict | None, thread: str, *, limit: int) -> RunReport:
        config = self._config(thread, limit)
        try:
            await self._stream(self._fix_graph, inputs, config)
        except asyncio.CancelledError:
            await asyncio.shield(self._settle(thread, "cancelled while observing; rolled back"))
            raise
        except Exception as exc:
            await self._settle(thread, f"harness error: {exc}; rolled back")
            raise
        return self._report(await self._fix_graph.aget_state(config))

    def _report(self, state) -> RunReport:
        v = state.values
        contract_id = v.get("contract_id", "")
        evidence = Evidence(v["evidence"]) if v.get("evidence") else None
        ex = self.executor.name if self.executor else "none"
        if state.next:
            return RunReport(contract_id, None, evidence, ex, "awaiting human approval",
                             status="awaiting_approval", reasons=v.get("decision_reasons", []))
        result = v.get("result", "")
        if result == "dry_run":
            return RunReport(contract_id, None, evidence, ex, v.get("detail", ""), status="dry_run")
        if result == "held":
            return RunReport(contract_id, Outcome.BLOCKED, evidence, ex, v.get("detail", ""), status="held")
        outcome = Outcome.REJECTED if v.get("rejected") else Outcome(v["outcome"])
        detail = v.get("detail", "")
        if v.get("rejected"):
            detail = f"rejected by {v.get('rejected_by') or 'a human'}: {v['rejected']}"
        return RunReport(
            contract_id, outcome, evidence, ex, detail,
            baselines=v.get("baselines", {}), timeline=v.get("timeline", []),
            rollbacks=v.get("rollbacks", []), next_candidates=v.get("next_candidates", []),
        )

    # ── outcomes the harness did not run itself ─────────────────────────

    async def record_human_outcome(
        self,
        prediction: dict,
        runbook: dict,
        *,
        success: bool,
        verified_by: str,
        note: str = "",
    ) -> str | None:
        """An operator applied ``runbook`` themselves and attested the result.

        Stored as a normal attempt with ``evidence="human"``: it feeds memory (so recommendation-only
        deployments still learn) but is distinguishable from, and weaker than, a telemetry-verified
        canary. Returns the contract id, or None when this incident already has a finished harness
        attempt (so a click cannot double-count a canary) or no verifiable contract can be derived.
        """
        await self.start()
        incident_id = prediction.get("id") or ""
        if any(a.status == "finished" for a in self.memory.attempts_for_incident(incident_id)):
            return None
        signature, _ = self.memory.record_incident(prediction)
        ctx = ProposalContext(
            prediction=prediction, signature=signature, recalled=[], incident_id=incident_id,
            entity_id=prediction.get("entity_id", ""), namespace=incident_namespace(prediction, self.namespace),
            deployment=deployment_name(prediction),
            observable_metrics=await self._observable(prediction.get("entity_id", "")), memory=self.memory,
        )
        from .proposers import RunbookProposer

        proposals = await RunbookProposer([runbook]).propose(ctx)
        if not proposals:
            return None
        contract = proposals[0].contract
        self.memory.add_proposed(contract)
        outcome = Outcome.CONFIRMED if success else Outcome.REFUTED
        self.memory.record_outcome(
            contract.id, outcome, Evidence.HUMAN,
            {"detail": note or ("operator attested recovery" if success else "operator reported no recovery"),
             "verified_by": verified_by},
            approved_by=verified_by,
        )
        self._emit("human_outcome", f"{outcome.value} (operator-attested) for {contract.fix_class}",
                   contract_id=contract.id, incident_id=incident_id, outcome=outcome.value,
                   evidence=Evidence.HUMAN.value, fix_class=contract.fix_class)
        return contract.id

    # ── recovery ─────────────────────────────────────────────────────────

    async def _settle(self, thread: str, reason: str) -> None:
        """Roll back and close out an attempt whose run died without finishing."""
        contract_id = thread.rsplit(":", 1)[0]
        att = self.memory.get_attempt(contract_id)
        if att is None or att.status != "running" or self.executor is None:
            return  # nothing was applied, or it already finished
        state = await self._fix_graph.aget_state(self._config(thread))
        values = state.values or {}
        snapshots = values.get("snapshots") or {}
        evidence = Evidence.SIMULATED if self.executor.simulated else Evidence.CANARY
        contract = att.contract
        rollbacks: list[str] = []
        if values.get("design") and not values.get("arms_deleted") and hasattr(self.executor, "delete_arms"):
            # names are deterministic, so arms are found even if the crash hit mid-creation
            arms = values.get("arms") or self.executor.planned_arms(contract, values["design"])
            rollbacks += await self.executor.delete_arms(arms)
        if values.get("design") and not values.get("causal_confirmed"):
            # died during the controlled canary: the original workload was never changed
            detail = f"{reason.split(';')[0]}; canary arms removed, original workload untouched"
        elif snapshots:
            undone, events = await self._rollback_actions(contract, sorted(int(k) for k in snapshots), snapshots)
            rollbacks += undone
            for e in events:
                self._dispatch(e)
            detail = reason
        else:
            detail = f"{reason.split(';')[0]}; no checkpoint to roll back from - verify the workload manually"
            self._emit("needs_attention", detail, contract_id=contract.id, incident_id=contract.incident_id)
        self._record(contract, Outcome.INCONCLUSIVE, evidence, detail, rollbacks=rollbacks,
                     approved_by=att.approved_by)
        self._dispatch(self._verdict_event(contract, Outcome.INCONCLUSIVE, evidence, detail))

    async def recover_inflight(self) -> list[str]:
        """Call at startup: roll back any canary a previous process left applied and unfinished."""
        await self.start()
        recovered = []
        for contract_id in self.memory.running_attempts():
            await self._settle(f"{contract_id}:run", "process restarted mid-canary; change rolled back")
            recovered.append(contract_id)
        return recovered

    # ── autonomous convenience ───────────────────────────────────────────

    async def run(
        self,
        prediction: dict,
        approve: Callable[[Proposal], Awaitable[str | None]] | None = None,
        *,
        max_attempts: int = 3,
    ) -> tuple[Plan, list[RunReport]]:
        """Plan, then try proposals in rank order until one is confirmed.

        ``approve`` returns the approver's name, or None to stop (awaiting a human).
        """
        plan = await self.plan(prediction)
        reports: list[RunReport] = []
        for pr in plan.proposals[:max_attempts]:
            approver = await approve(pr) if approve else None
            report = await self.execute(pr.contract.id, approved_by=approver)
            reports.append(report)
            if report.status == "awaiting_approval" or report.outcome is Outcome.CONFIRMED:
                break
        return plan, reports
