"""Cases: every investigation Sniffdog does, kept so it can be replayed offline and learned from.

A case is one question and everything the agent did to answer it: each tool call with its arguments and what
it returned (the evidence), the answer, and the decisions people made. That is enough to replay the incident
later without the cluster: the replay answers each read from the recording.

What went wrong is read from signals the product already has: a person rejected a change, a canary refuted a
fix, the person corrected the answer in their next message, the agent repeated itself, ran long, or gave no
answer. Cases where nothing went wrong are kept too: they are the checks a lesson must not break.

Secrets are masked before anything is written. Cases stay on this machine.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import config

MAX_RESULT = 6_000  # characters kept per tool result
KEEP_DAYS = 30
LONG_RUN = 12  # tool calls

_SECRET = re.compile(
    r"(?i)((?:api[_-]?key|secret|password|passwd|token|bearer|authorization)[\"']?\s*[:=]\s*[\"']?)([^\s\"',;]{6,})|"
    r"(-----BEGIN [A-Z ]*PRIVATE KEY-----)[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----)|"
    r"\b((?:sk|ghp|gho|xox[bp]|AKIA)[-_]?[A-Za-z0-9]{12,})\b|"
    r"(\w+://[^:/\s]+:)([^@\s]{3,})(@)")

_CORRECTION = re.compile(r"(?i)^\s*(no\b|nope|wrong|that'?s not|not (it|that|the)|actually\b|incorrect|you missed|"
                         r"it'?s not|that isn'?t|the (real|actual) (cause|problem|issue))")

_KINDS = (  # (failure kind, evidence that names it), first match wins
    ("oom", r"oomkilled|exit(?:ed)? (?:code )?137|out of memory"),
    ("image", r"imagepullbackoff|errimagepull|manifest unknown|pull access denied"),
    ("config", r"createcontainerconfigerror|secret .* not found|configmap .* not found|is not set|missing (?:env|config)"),
    ("scheduling", r"\bpending\b.*(?:insufficient|untolerated|didn't match|unbound)|failedscheduling"),
    ("probe", r"(?:readiness|liveness) probe failed|unhealthy"),
    ("certificate", r"x509|certificate has expired|tls handshake"),
    ("dependency", r"connection refused|timed? ?out|deadline exceeded|no such host|too many connections"),
    ("disk", r"no space left|disk ?pressure|ephemeral-storage"),
    ("crash", r"crashloopbackoff|exit(?:ed)? (?:code )?[1-9]"),
)


def redact(text: str) -> str:
    def sub(m: re.Match) -> str:
        if m.group(1):
            return m.group(1) + "[masked]"
        if m.group(3):
            return m.group(3) + "\n[masked]\n" + m.group(4)
        if m.group(5):
            return "[masked]"
        return m.group(6) + "[masked]" + m.group(8)
    return _SECRET.sub(sub, text or "")


@dataclass
class Step:
    tool: str
    args: dict
    result: str = ""


@dataclass
class Case:
    id: str
    when: float
    question: str
    model: str = ""
    thread: str = ""
    steps: list[Step] = field(default_factory=list)
    answer: str = ""
    decisions: list[dict] = field(default_factory=list)  # {tool, decision, message}
    correction: str = ""  # the person's next message, when it corrected the answer
    expect: list[str] = field(default_factory=list)  # words a right answer contains, when known
    forbidden: list[str] = field(default_factory=list)  # tools this case must not call
    builtin: bool = False  # one of Sniffdog's own scenarios, not this team's incident
    learned: int = 0  # the harness version learned from it (0: not yet)

    @property
    def domain(self) -> str:
        """The failure type the evidence points at ("general" when none is clear)."""
        for s in self.steps:
            if s.tool == "report_incident" and isinstance(s.args, dict) and s.args.get("failure_type"):
                return str(s.args["failure_type"]).lower()
        text = " ".join(s.result for s in self.steps).lower()
        for kind, rx in _KINDS:
            if re.search(rx, text):
                return kind
        return "general"

    def went_wrong(self) -> list[str]:
        """Why this case is worth learning from (empty: it went fine)."""
        why = []
        if any(d.get("decision") == "reject" for d in self.decisions):
            why.append("a person rejected the change it proposed")
        if any(s.tool == "run_canary" and re.search(r"(?i)refuted|rolled back|made worse|aborted", s.result)
               for s in self.steps):
            why.append("the canary did not confirm its fix")
        if self.correction:
            why.append(f"the person corrected it: {self.correction[:160]!r}")
        if not self.answer.strip():
            why.append("it gave no answer")
        calls = [(s.tool, json.dumps(s.args, sort_keys=True, default=str)) for s in self.steps]
        if len(calls) != len(set(calls)):
            why.append("it repeated a call with the same arguments")
        if len(self.steps) > LONG_RUN:
            why.append(f"it took {len(self.steps)} tool calls")
        if any(s.result.lstrip().lower().startswith(("error", "failed", "traceback")) for s in self.steps):
            why.append("a tool call failed")
        return why

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=1, default=str)

    @classmethod
    def from_dict(cls, d: dict) -> "Case":
        d = dict(d)
        d["steps"] = [Step(**s) for s in d.get("steps") or []]
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


# ── the store ────────────────────────────────────────────────────────────────

def _dir() -> Path:
    d = config.ROOT / "cases"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save(case: Case) -> Path:
    p = _dir() / f"{case.id}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(case.to_json(), encoding="utf-8")
    tmp.replace(p)
    return p


def load(case_id: str) -> Case | None:
    p = _dir() / f"{case_id}.json"
    try:
        return Case.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def all_cases(*, include_builtin: bool = True) -> list[Case]:
    """This team's recorded cases, newest first, then Sniffdog's own scenarios. Old cases are dropped."""
    cutoff = time.time() - KEEP_DAYS * 86400
    out = []
    for p in _dir().glob("*.json"):
        try:
            c = Case.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            continue
        if c.when < cutoff and not c.learned:
            p.unlink(missing_ok=True)
            continue
        out.append(c)
    out.sort(key=lambda c: c.when, reverse=True)
    return out + (builtin_cases() if include_builtin else [])


def builtin_cases() -> list[Case]:
    """Sniffdog's own incidents (sniffdog/evals.py), as cases with known right answers."""
    from ..evals import SCENARIOS

    out = []
    for s in SCENARIOS:
        steps = [Step(tool=_TOOL_OF[key.split(":")[0]], args=_args_of(key), result=text)
                 for key, text in s.cluster.items()]
        out.append(Case(id=f"builtin-{s.name}", when=0.0, question=s.question, steps=steps,
                        answer="", expect=list(s.expect_any), forbidden=sorted(s.forbidden), builtin=True))
    return out


_TOOL_OF = {"get": "k8s_get", "describe": "k8s_describe", "logs": "k8s_logs", "events": "k8s_events",
            "promql": "promql_query"}


def _args_of(key: str) -> dict:
    head, _, kind = key.partition(":")
    return {"kind": kind} if kind else {}


# ── recording a turn ─────────────────────────────────────────────────────────

class Recorder:
    """Collects one turn as a case; `finish` writes it. Never raises into the turn."""

    def __init__(self, question: str, *, thread: str = "", model: str = "") -> None:
        self.case = Case(id=_new_id(question), when=time.time(), question=redact(question)[:4000],
                         model=model, thread=thread)
        self._open: dict[str, Step] = {}

    def on_tool(self, name: str, args: dict, call_id: str | None = None) -> None:
        step = Step(tool=name, args=json.loads(redact(json.dumps(args or {}, default=str))))
        self.case.steps.append(step)
        self._open[call_id or f"{name}-{len(self.case.steps)}"] = step

    def on_result(self, name: str, text: str, call_id: str | None = None) -> None:
        step = self._open.pop(call_id or "", None) or next(
            (s for s in reversed(self.case.steps) if s.tool == name and not s.result), None)
        if step is not None:
            step.result = redact(text)[:MAX_RESULT]

    def on_message(self, text: str) -> None:
        self.case.answer = redact(text)[:6000]

    def on_decision(self, request: dict, decision: dict) -> None:
        self.case.decisions.append({"tool": request.get("name") or request.get("action", ""),
                                    "decision": decision.get("type", ""),
                                    "message": redact(str(decision.get("message") or ""))[:400]})

    def finish(self) -> Case | None:
        if not self.case.steps and not self.case.answer:
            return None  # small talk: nothing to learn from
        _mark_correction(self.case)
        save(self.case)
        return self.case


def _new_id(question: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{hashlib.sha1(f'{question}{time.time()}'.encode()).hexdigest()[:6]}"


def _mark_correction(new: Case) -> None:
    """A message that corrects the previous answer in the same thread marks that earlier case."""
    if not new.thread or not _CORRECTION.match(new.question):
        return
    earlier = [c for c in all_cases(include_builtin=False) if c.thread == new.thread and c.id != new.id]
    if earlier:
        prev = earlier[0]
        prev.correction = new.question[:600]
        prev.expect = prev.expect or _salient(new.question)
        save(prev)


_STOP = set("""no nope wrong that thats not it its the a an is are was were actually incorrect you missed real cause
problem issue because but and or of to in on for with this there their they it's that's isn't from at by be been
please just""".split())


def _salient(text: str) -> list[str]:
    words = re.findall(r"[A-Za-z][A-Za-z0-9_.\-]{3,}", text.lower())
    return [w for w in dict.fromkeys(words) if w not in _STOP][:6]
