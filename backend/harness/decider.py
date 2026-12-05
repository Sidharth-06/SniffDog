"""Fast typed decisions ("System One"): calibrated answers to closed questions, in milliseconds.

"An LLM writes, a decider decides, code acts." Sniffdog asks a decider closed questions (which
failure type is this? which cause do these logs show? is this command destructive?) and code acts
on the answer, so routine judgements cost milliseconds instead of a generation.

Every backend speaks the same question format, the ``system_one`` wire protocol of TypeSafe's Jev
(``POST /v1/systemone``):

``noul``    a yes/no statement, answered as P(true)
``choice``  one option from a labelled map (+ per-option probabilities and a confidence)
``score``   a position on an ordered scale of 2-10 described levels

Backends:

``LayaDecider``       Laya (Apache-2.0, open weights) in this process: self-hosted, air-gap friendly
``SystemOneDecider``  any /v1/systemone server: hosted Jev, or ``laya-serve`` inside the cluster
``RuleDecider``       deterministic rules; the floor every model must beat

Rules of use, from the published failure modes of these models:
* offer an explicit ``unknown`` option, or ambiguous cases are forced into a wrong answer;
* keep the state short and relevant (irrelevant state degrades accuracy; contexts are 512-64k);
* act only on confident answers (``Answer.accept``) and escalate the rest to a model or a human;
* never use them for arithmetic, policy enforcement, or the causal statistics: that stays code;
* anything sent to a hosted decider is secret-redacted first.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

import httpx

from .redaction import redact

logger = logging.getLogger(__name__)

UNKNOWN = "unknown"


@dataclass
class Answer:
    type: str  # noul | choice | score
    value: Any  # P(true) | chosen option | expected level
    probabilities: dict[str, float] = field(default_factory=dict)
    confidence: float | None = None

    def accept(self, threshold: float) -> bool:
        """Act on this answer only when the decider is confident (and did not say 'unknown')."""
        if self.type == "noul":
            return max(self.value, 1 - self.value) >= threshold
        return self.value != UNKNOWN and (self.confidence or 0.0) >= threshold

    def to_dict(self) -> dict:
        return {"type": self.type, "value": self.value, "probabilities": self.probabilities,
                "confidence": self.confidence}


@dataclass
class Decision:
    answers: dict[str, Answer]
    backend: str
    latency_ms: float
    truncated: bool = False  # the state did not fit the model's context
    usage: dict = field(default_factory=dict)


class Decider(Protocol):
    name: str

    def decide(self, state: Any, questions: dict[str, dict]) -> Decision: ...


def choice(instructions: str, options: dict[str, str], *, unknown: str | None = "none of these fit") -> dict:
    """A choice question; an explicit 'unknown' option is added unless disabled."""
    criteria = dict(options)
    if unknown:
        criteria[UNKNOWN] = unknown
    return {"type": "choice", "instructions": instructions, "criteria": criteria}


def noul(instructions: str, *, true: str | None = None, false: str | None = None) -> dict:
    q: dict = {"type": "noul", "instructions": instructions}
    if true or false:
        q["criteria"] = {"true": true or "yes", "false": false or "no"}
    return q


def _parse(raw: dict) -> Answer:
    kind = raw.get("type") or ("noul" if "noul" in raw else "choice" if "choice" in raw else "score")
    if kind == "noul":
        p = float(raw["noul"])
        return Answer("noul", p, {"true": p, "false": 1 - p}, max(p, 1 - p))
    value = raw.get(kind)
    return Answer(kind, value, {str(k): float(v) for k, v in (raw.get("probabilities") or {}).items()},
                  raw.get("confidence"))


# ── backends ────────────────────────────────────────────────────────────────

class SystemOneDecider:
    """Any server speaking POST /v1/systemone: hosted Jev or a self-hosted laya-serve."""

    def __init__(self, base_url: str, *, api_key: str | None = None, model: str = "jev-latest",
                 timeout: float = 10.0, hosted: bool | None = None,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        # anything leaving for a third party is redacted; a cluster-local laya-serve need not be
        self.hosted = hosted if hosted is not None else "typesafe.ai" in self.base_url
        self.name = "jev" if self.hosted else "system-one"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout, headers=headers, transport=transport)

    def decide(self, state: Any, questions: dict[str, dict]) -> Decision:
        if self.hosted:
            state, _ = redact(state)
        t0 = time.perf_counter()
        r = self._client.post("/v1/systemone", json={"model": self.model, "state": state, "questions": questions})
        r.raise_for_status()
        body = r.json()
        usage = body.get("usage") or {}
        return Decision({k: _parse(v) for k, v in body["answers"].items()}, self.name,
                        (time.perf_counter() - t0) * 1000, bool(usage.get("truncated")), usage)


class LayaDecider:
    """Laya in this process (Apache-2.0 open weights; CPU works, a GPU makes it ~3x faster)."""

    name = "laya"

    def __init__(self, model: str = "convaiinnovations/laya", *, subfolder: str | None = None,
                 device: str | None = None, max_len: int | None = None) -> None:
        import laya  # optional dependency: pip install laya

        self._agent = laya.load(model, subfolder=subfolder, device=device)
        self.max_len = max_len
        self.name = f"laya{'/' + subfolder if subfolder else ''}"

    def decide(self, state: Any, questions: dict[str, dict]) -> Decision:
        t0 = time.perf_counter()
        out = self._agent.predict(state, questions, max_len=self.max_len)
        usage = out.get("usage") or {}
        return Decision({k: _parse(v) for k, v in out["answers"].items()}, self.name,
                        (time.perf_counter() - t0) * 1000, bool(usage.get("truncated")), usage)


class RuleDecider:
    """Deterministic answers from per-question rules; anything a rule cannot answer is 'unknown'.

    ``rules`` maps a question id to ``fn(state, question) -> option | P(true) | None``.
    """

    name = "rules"

    def __init__(self, rules: dict[str, Callable[[Any, dict], Any]]) -> None:
        self.rules = rules

    def decide(self, state: Any, questions: dict[str, dict]) -> Decision:
        t0 = time.perf_counter()
        answers = {}
        for qid, q in questions.items():
            fn = self.rules.get(qid)
            v = fn(state, q) if fn else None
            if q["type"] == "noul":
                p = 0.5 if v is None else float(v)
                answers[qid] = Answer("noul", p, {"true": p, "false": 1 - p}, max(p, 1 - p))
            else:
                opt = v if v in (q.get("criteria") or {}) else UNKNOWN
                answers[qid] = Answer(q["type"], opt, {opt: 1.0}, 1.0 if opt != UNKNOWN else 0.0)
        return Decision(answers, self.name, (time.perf_counter() - t0) * 1000)


def from_env() -> Decider | None:
    """SNIFFDOG_DECIDER = off | laya | jev | url;  _URL, _API_KEY, _MODEL configure jev/url."""
    kind = os.getenv("SNIFFDOG_DECIDER", "off").strip().lower()
    if kind in ("", "off", "none"):
        return None
    if kind == "laya":
        return LayaDecider(os.getenv("SNIFFDOG_DECIDER_MODEL", "convaiinnovations/laya"),
                           subfolder=os.getenv("SNIFFDOG_DECIDER_SUBFOLDER") or None)
    url = os.getenv("SNIFFDOG_DECIDER_URL", "https://api.typesafe.ai" if kind == "jev" else "")
    if not url:
        raise ValueError("SNIFFDOG_DECIDER=url needs SNIFFDOG_DECIDER_URL (e.g. a laya-serve endpoint)")
    return SystemOneDecider(url, api_key=os.getenv("SNIFFDOG_DECIDER_API_KEY"),
                            model=os.getenv("SNIFFDOG_DECIDER_MODEL", "jev-latest"))
