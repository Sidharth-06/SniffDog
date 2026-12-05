"""Attention: Sniffdog takes as little of the team's attention as it can, and gives as much as it can for it.

Every message, notification and question costs someone's attention, so everything Sniffdog does or says on
its own goes through here (the principle and its rules come from DeepSeek's dsh-superagent design, MIT):

- **It acts on its own only when a rule the team wrote allows it.** A prediction is investigated without a
  person asking only when it matches a rule of the proactive policy, and the policy starts in `observe`: it
  records what Sniffdog *would* have done, and does nothing, until the team has read those and switched to
  `auto`. Every piece of proactive work carries its mandate (which rule, which mode, which policy version), so
  "why did Sniffdog do that?" always has an answer. A person asking is never gated: that is an explicit request.
- **It speaks only when a person must act or can use a result,** and once: the same incident is not announced
  twice in a window, unless what is new needs a person.
- **What needs a person comes first.** `needs_you()` is the one list the home screen and the brief open with:
  each row says what it waits for and how to act on it, and a healthy state takes no space.

    SNIFFDOG_PROACTIVE=off|observe|auto   overrides the saved mode (SNIFFDOG_AUTO_FIX=true still means auto)
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .backends import HOME

MODES = ("off", "observe", "auto")
SEVERITY = {"info": 0, "low": 1, "medium": 2, "warning": 2, "high": 3, "critical": 4}
QUIET_S = 30 * 60  # the same incident is not announced twice within this window


@dataclass
class Rule:
    """A kind of work Sniffdog may start without being asked."""

    name: str
    words: str = ""  # what the team wants, in their words (shown with every mandate)
    severity_at_least: str = "high"
    min_confidence: float = 0.7
    namespaces: list[str] = field(default_factory=list)  # empty: any
    kinds: list[str] = field(default_factory=list)  # failure types; empty: any

    def matches(self, prediction: dict) -> bool:
        sev = SEVERITY.get(str(prediction.get("severity", "info")).lower(), 0)
        if sev < SEVERITY.get(self.severity_at_least, 3):
            return False
        if float(prediction.get("confidence") or 0) < self.min_confidence:
            return False
        ns = str(prediction.get("namespace") or "")
        if self.namespaces and ns not in self.namespaces:
            return False
        kind = str(prediction.get("failure_type") or prediction.get("kind") or "").lower()
        return not self.kinds or kind in [k.lower() for k in self.kinds]


DEFAULT_RULES = [Rule("serious predictions", "Investigate a predicted failure that is high or critical and likely.")]


@dataclass
class Policy:
    mode: str = "observe"
    rules: list[Rule] = field(default_factory=lambda: list(DEFAULT_RULES))

    @property
    def version(self) -> str:
        body = json.dumps({"mode": self.mode, "rules": [asdict(r) for r in self.rules]}, sort_keys=True)
        return hashlib.sha1(body.encode()).hexdigest()[:10]


def _policy_path() -> Path:
    return HOME / "proactive.json"


def policy() -> Policy:
    """The team's proactive policy: the saved one, the default otherwise; the environment can override the mode."""
    try:
        d = json.loads(_policy_path().read_text(encoding="utf-8"))
        p = Policy(mode=d.get("mode", "observe"), rules=[Rule(**r) for r in d.get("rules", [])] or list(DEFAULT_RULES))
    except (OSError, ValueError, TypeError):
        p = Policy()
    env = os.getenv("SNIFFDOG_PROACTIVE", "").strip().lower()
    if env in MODES:
        p.mode = env
    elif os.getenv("SNIFFDOG_AUTO_FIX", "").strip().lower() in ("1", "true", "yes"):
        p.mode = "auto"  # the switch this setting replaced
    if p.mode not in MODES:
        p.mode = "observe"
    return p


def save_policy(p: Policy) -> None:
    _policy_path().parent.mkdir(parents=True, exist_ok=True)
    _policy_path().write_text(json.dumps({"mode": p.mode, "rules": [asdict(r) for r in p.rules]}, indent=1),
                              encoding="utf-8")


@dataclass
class Decision:
    act: bool
    mode: str
    rule: str = ""
    why: str = ""
    policy_version: str = ""

    def mandate(self) -> dict:
        return {"rule": self.rule, "mode": self.mode, "policy_version": self.policy_version, "why": self.why}


def decide(prediction: dict) -> Decision:
    """May Sniffdog investigate this prediction without being asked? Observed work is recorded either way."""
    p = policy()
    rule = next((r for r in p.rules if r.matches(prediction)), None)
    if p.mode == "off" or rule is None:
        why = "proactive work is off" if p.mode == "off" else "no rule of the team's covers it"
        return Decision(False, p.mode, "", why, p.version)
    if p.mode == "observe":
        d = Decision(False, "observe", rule.name, f"would investigate under the rule '{rule.name}'", p.version)
        _journal("proactive.observed", f"would have investigated {_what(prediction)} (rule: {rule.name})",
                 prediction, d)
        return d
    d = Decision(True, "auto", rule.name, f"investigating under the rule '{rule.name}'", p.version)
    _journal("proactive.accepted", f"investigating {_what(prediction)} on its own (rule: {rule.name})", prediction, d)
    return d


def _what(prediction: dict) -> str:
    ns, wl = prediction.get("namespace") or "", prediction.get("workload") or prediction.get("deployment") or ""
    kind = prediction.get("failure_type") or prediction.get("kind") or "a failure"
    return f"{kind} on {ns}/{wl}".rstrip("/") if wl else str(kind)


def _journal(kind: str, words: str, prediction: dict, d: Decision) -> None:
    try:
        from backend.harness import journal

        journal.write(kind, words, ref=str(prediction.get("id") or ""), namespace=str(prediction.get("namespace") or ""),
                      workload=str(prediction.get("workload") or prediction.get("deployment") or ""),
                      detail={"mandate": d.mandate(), "severity": prediction.get("severity"),
                              "confidence": prediction.get("confidence")})
    except Exception:  # noqa: BLE001 - deciding never fails over a note
        pass


# ── speaking once ────────────────────────────────────────────────────────────

_SAID: dict[str, float] = {}
_SAID_LOCK = threading.Lock()


def worth_saying(key: str, *, needs_person: bool = False, now: float | None = None) -> bool:
    """Should this be said now? Something that needs a person always is; anything else about the same thing
    (`key`: an incident, a workload and failure type) is said once per window."""
    now = time.time() if now is None else now
    with _SAID_LOCK:
        last = _SAID.get(key)
        if needs_person or last is None or now - last >= QUIET_S:
            _SAID[key] = now
            for k in [k for k, t in _SAID.items() if now - t > 4 * QUIET_S]:
                _SAID.pop(k, None)
            return True
        return False


def prediction_key(prediction: dict) -> str:
    return "prediction:" + ":".join(str(prediction.get(k) or "") for k in ("namespace", "workload", "failure_type"))


# ── what needs a person now ──────────────────────────────────────────────────

@dataclass
class Need:
    what: str  # what waits, in words
    action: str  # what the person does about it
    key: str = ""  # the home-screen key that does it, when there is one
    ref: str = ""
    urgent: bool = False


def needs_you(*, fixes: list[dict] | None = None, timers: list[dict] | None = None, inbox: list[dict] | None = None,
              now: float | None = None) -> list[Need]:
    """Everything waiting for a person, most urgent first. Healthy: an empty list. The callers pass what they
    already loaded; what they do not pass is read here, quietly (a missing piece never fails the list)."""
    now = time.time() if now is None else now
    out: list[Need] = []
    for t in timers if timers is not None else _timers():
        left = (t.get("deadline") or now) - now
        if t.get("status") == "failed":
            out.append(Need(f"the undo of {t['id']} failed: the change is still in the cluster",
                            "undo it by hand, or keep it", "u", t["id"], urgent=True))
        elif t.get("status") == "armed" and left <= 10 * 60:
            out.append(Need(f"{t['id']} is undone in {max(0, int(left // 60))} min unless kept", "keep or undo it",
                            "k", t["id"], urgent=left <= 3 * 60))
    for f in fixes if fixes is not None else _fixes():
        if f.get("status") in ("proposed", "awaiting_approval"):
            out.append(Need(f"fix {f['id']} for {f.get('workload') or '?'} waits for approval", "approve or reject it",
                            "a", f["id"]))
    unread = [m for m in (inbox if inbox is not None else _inbox()) if not (m.get("read") or m.get("read_at"))]
    if unread:
        out.append(Need(f"{len(unread)} message{'s' if len(unread) != 1 else ''} for you in the inbox", "read them",
                        "4"))
    observed = _observed(now)
    if observed:
        out.append(Need(f"{len(observed)} thing{'s' if len(observed) != 1 else ''} Sniffdog would have investigated "
                        "on its own", "review them, then switch proactive work to auto if they look right", "5"))
    out.sort(key=lambda n: not n.urgent)
    return out


def _timers() -> list[dict]:
    try:
        from backend.harness import undo as U

        return [r for r in U.all_records(30) if r.get("status") in (U.ARMED, U.FAILED)]
    except Exception:  # noqa: BLE001
        return []


def _fixes() -> list[dict]:
    try:
        from .backends import get_backend

        return get_backend().fixes(limit=40)
    except Exception:  # noqa: BLE001
        return []


def _inbox() -> list[dict]:
    try:
        from .backends import get_backend

        return get_backend().inbox(False)
    except Exception:  # noqa: BLE001
        return []


def _observed(now: float) -> list[dict]:
    """Observed proactive work of the last day that nobody has reviewed yet."""
    try:
        from backend.harness import journal

        rows = journal.read(now - 86400, kinds=("proactive.observed",))
    except Exception:  # noqa: BLE001
        return []
    try:
        seen = float(json.loads((HOME / "proactive-reviewed.json").read_text(encoding="utf-8")).get("until", 0))
    except (OSError, ValueError):
        seen = 0.0
    return [r for r in rows if r.get("at", 0) > seen]


def mark_reviewed(now: float | None = None) -> None:
    """The person has read the observed work: it stops asking for attention."""
    (HOME / "proactive-reviewed.json").write_text(json.dumps({"until": time.time() if now is None else now}),
                                                  encoding="utf-8")
