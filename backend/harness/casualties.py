"""What died, and why: turning what the cluster still remembers into a story a person can read with coffee.

Kubernetes forgets fast. Events go after an hour; a crashed container's logs go with its pod. So a brief is built
from every source that still has something, most exact first:

1. the black box (``sniffdog brief --live``), which recorded each death at the moment it happened;
2. the API: container states and restart counts, pod phases, deployment conditions, the events that remain,
   and the ReplicaSet history (what changed before the first death);
3. Prometheus, when there is one: restarts the API has forgotten, and memory before each death.

Everything here is pure: plain dicts in the API's camelCase shape in, dataclasses out. No I/O, no printing.
Counts are honest: when a number can only be a lower bound (a pod that restarted before the window began, a pod
that is gone), it is marked so and said so.
"""

from __future__ import annotations

import datetime as _dt
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field

# how a death is named, most telling first (a crash-looping pod whose last exit was an OOM kill is an OOM story)
CAUSE_ORDER = ["OOMKilled", "ImagePull", "ConfigError", "Crash", "Evicted", "Unschedulable", "RolloutStuck"]
CAUSE_WORDS = {"OOMKilled": "OOMKilled", "ImagePull": "can't pull its image", "ConfigError": "can't start: config",
               "Crash": "crashed", "Evicted": "evicted", "Unschedulable": "can't be scheduled",
               "RolloutStuck": "rollout stuck"}
# a single event of these is worth a dossier; a single plain crash goes to "also noticed"
SERIOUS = {"OOMKilled", "ImagePull", "ConfigError", "Evicted", "Unschedulable", "RolloutStuck"}
PULL = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName", "ErrImageNeverPull"}
CONFIG = {"CreateContainerConfigError", "CreateContainerError", "RunContainerError"}
UNSCHEDULABLE_AFTER = 300.0
SYSTEM_NAMESPACES = re.compile(r"^(kube-.*|.*-system|local-path-storage)$")
ERRORISH = re.compile(r"(error|exception|fatal|panic|killed|traceback|out of memory|oom|refused|denied|timeout|"
                      r"failed|cannot|can't|unable)", re.I)


def is_system(namespace: str) -> bool:
    return bool(SYSTEM_NAMESPACES.match(namespace or ""))


def ts(text) -> float | None:
    if not text:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    if isinstance(text, _dt.datetime):
        return text.timestamp()
    try:
        return _dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ── whose pod is it ──────────────────────────────────────────────────────────

def owner_of(pod: dict, rs_owner: dict[tuple[str, str], tuple[str, str]]) -> tuple[str, str]:
    """(kind, name) of the workload a pod belongs to: a Deployment through its ReplicaSet, else its own owner."""
    meta = pod.get("metadata") or {}
    ns = meta.get("namespace", "")
    refs = [r for r in meta.get("ownerReferences") or [] if r.get("controller", True)]
    if not refs:
        return "Pod", meta.get("name", "")
    ref = refs[0]
    kind, name = ref.get("kind", ""), ref.get("name", "")
    if kind == "ReplicaSet":
        if (ns, name) in rs_owner:
            return rs_owner[(ns, name)]
        stem, _, tail = name.rpartition("-")
        return ("Deployment", stem) if stem and re.fullmatch(r"[a-z0-9]{5,10}", tail) else ("ReplicaSet", name)
    if kind == "Job":
        stem, _, tail = name.rpartition("-")
        return ("CronJob", stem) if stem and tail.isdigit() else ("Job", name)
    return kind, name


def rs_owners(replicasets: list[dict]) -> dict[tuple[str, str], tuple[str, str]]:
    out = {}
    for rs in replicasets:
        meta = rs.get("metadata") or {}
        ref = next((r for r in meta.get("ownerReferences") or [] if r.get("kind") == "Deployment"), None)
        if ref:
            out[(meta.get("namespace", ""), meta.get("name", ""))] = ("Deployment", ref.get("name", ""))
    return out


def workload_of_pod_name(pod: str) -> str:
    """A Deployment's name from one of its pod names (`checkout-7d9f8c6b5-x2x9q` → `checkout`), for pods that are gone."""
    parts = pod.split("-")
    if len(parts) >= 3 and re.fullmatch(r"[a-z0-9]{5,10}", parts[-2]) and re.fullmatch(r"[a-z0-9]{5}", parts[-1]):
        return "-".join(parts[:-2])
    return pod


# ── the casualty ─────────────────────────────────────────────────────────────

@dataclass
class Death:
    at: float | None
    pod: str
    container: str = ""
    cause: str = "Crash"
    exit_code: int | None = None
    message: str = ""
    source: str = "api"  # blackbox | api | event | prometheus
    restart_count: int | None = None


@dataclass
class Casualty:
    namespace: str
    workload: str
    kind: str = "Deployment"
    causes: dict = field(default_factory=dict)  # cause -> number of deaths
    deaths: int = 0
    lower_bound: bool = False
    first: float | None = None
    last: float | None = None
    still_dying: bool = False
    dying_now: str = ""  # what it is doing right now, e.g. "CrashLoopBackOff"
    pods: list = field(default_factory=list)
    container: str = ""
    exit_code: int | None = None
    message: str = ""
    image: str = ""
    memory_limit_mi: float | None = None
    change: dict = field(default_factory=dict)  # what changed before the first death
    memory: dict = field(default_factory=dict)  # {"series": [...], "peak_mi", "limit_mi"}
    cpu_throttled_pct: float | None = None
    last_words: list = field(default_factory=list)
    words_source: str = ""  # blackbox | previous logs | "" (not captured)
    recurrence: str = ""
    next_step: str = ""
    next_note: str = ""

    @property
    def cause(self) -> str:
        return min(self.causes, key=lambda c: CAUSE_ORDER.index(c) if c in CAUSE_ORDER else 99) if self.causes \
            else "Crash"

    @property
    def ref(self) -> str:
        return f"{self.namespace}/{self.workload}"

    @property
    def serious(self) -> bool:
        return self.still_dying or self.deaths >= 2 or self.cause in SERIOUS

    def severity(self) -> tuple:
        return (0 if self.still_dying else 1, CAUSE_ORDER.index(self.cause) if self.cause in CAUSE_ORDER else 99,
                -self.deaths, -(self.last or 0))

    def headline(self) -> str:
        """`OOMKilled 4 times, last 02:14`-style words (the time is added by whoever renders it)."""
        parts = []
        for cause, n in sorted(self.causes.items(), key=lambda kv: CAUSE_ORDER.index(kv[0])
                               if kv[0] in CAUSE_ORDER else 99):
            word = CAUSE_WORDS.get(cause, cause)
            if cause == "Crash" and self.exit_code not in (None, 0):
                word = f"crashed (exit {self.exit_code})"
            if cause in ("ImagePull", "ConfigError", "Unschedulable", "RolloutStuck"):
                parts.append(word)
            else:
                more = "+" if self.lower_bound else ""
                parts.append(f"{word} {_times(n)}{more}")
        return ", ".join(parts) or "died"

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(cause=self.cause, headline=self.headline(), ref=self.ref, serious=self.serious)
        return d


def _times(n: int) -> str:
    return {1: "once", 2: "twice"}.get(n, f"{n} times")


# ── reading deaths out of what the API still has ─────────────────────────────

def deaths_from_pod(pod: dict, since: float, now: float) -> tuple[list[Death], list[tuple[str, str]], bool]:
    """(deaths in the window, [(state now, message)], whether the count is only a lower bound)."""
    meta, spec, st = pod.get("metadata") or {}, pod.get("spec") or {}, pod.get("status") or {}
    name = meta.get("name", "")
    started = ts(st.get("startTime")) or ts(meta.get("creationTimestamp")) or 0.0
    out: list[Death] = []
    now_states: list[tuple[str, str]] = []
    lower = False
    if st.get("reason") == "Evicted" or (st.get("phase") == "Failed" and "evict" in (st.get("message") or "").lower()):
        at = max([ts(c.get("lastTransitionTime")) or 0 for c in st.get("conditions") or []] + [started]) or None
        if at is None or at >= since:
            out.append(Death(at, name, cause="Evicted", message=(st.get("message") or "")[:240]))
        return out, now_states, lower
    if st.get("phase") == "Pending":
        sched = next((c for c in st.get("conditions") or [] if c.get("type") == "PodScheduled"), None)
        if sched and sched.get("status") == "False" and sched.get("reason") == "Unschedulable":
            since_when = ts(sched.get("lastTransitionTime")) or ts(meta.get("creationTimestamp")) or now
            if now - since_when >= UNSCHEDULABLE_AFTER:
                out.append(Death(since_when, name, cause="Unschedulable", message=(sched.get("message") or "")[:240]))
                now_states.append(("Unschedulable", sched.get("message") or ""))
    for c in (st.get("containerStatuses") or []) + (st.get("initContainerStatuses") or []):
        cname, restarts = c.get("name", ""), c.get("restartCount") or 0
        waiting = (c.get("state") or {}).get("waiting") or {}
        reason = waiting.get("reason") or ""
        if reason in PULL:
            out.append(Death(now, name, cname, cause="ImagePull", message=(waiting.get("message") or "")[:240]))
            now_states.append((reason, waiting.get("message") or ""))
        elif reason in CONFIG:
            out.append(Death(now, name, cname, cause="ConfigError", message=(waiting.get("message") or "")[:240]))
            now_states.append((reason, waiting.get("message") or ""))
        elif reason == "CrashLoopBackOff":
            now_states.append((reason, waiting.get("message") or ""))
        last = (c.get("lastState") or {}).get("terminated") or {}
        finished = ts(last.get("finishedAt"))
        if not restarts or not last or finished is None or finished < since:
            continue
        cause = "OOMKilled" if last.get("reason") == "OOMKilled" else "Crash"
        # every restart of a pod that started inside the window is a death we can count exactly;
        # a pod older than the window may have restarted before it began, so its count is a lower bound
        exact = started >= since
        n = restarts if exact else 1
        lower |= not exact and restarts > 1
        for i in range(n):
            out.append(Death(finished if i == 0 else None, name, cname, cause=cause, exit_code=last.get("exitCode"),
                             message=(last.get("message") or "")[:240], restart_count=restarts - i))
    _ = spec
    return out, now_states, lower


def deaths_from_events(events: list[dict], since: float) -> list[tuple[str, str, str, Death, int]]:
    """(namespace, kind, name, death, how many) from events that still exist: mostly evictions and OOM kills of
    pods that are already gone."""
    out = []
    for e in events:
        if e.get("type") != "Warning":
            continue
        reason = e.get("reason") or ""
        obj = e.get("involvedObject") or {}
        last = ts(e.get("lastTimestamp")) or ts(e.get("eventTime")) or ts((e.get("metadata") or {}).get(
            "creationTimestamp"))
        if last is None or last < since:
            continue
        cause = {"Evicted": "Evicted", "OOMKilling": "OOMKilled", "FailedScheduling": "Unschedulable"}.get(reason)
        if cause is None:
            continue
        count = int(e.get("count") or 1)
        if cause == "Unschedulable":
            count = 1  # one stuck pod, however often the scheduler retried
        out.append((obj.get("namespace") or (e.get("metadata") or {}).get("namespace", ""), obj.get("kind", ""),
                    obj.get("name", ""), Death(last, obj.get("name", ""), cause=cause,
                                               message=(e.get("message") or "")[:240], source="event"), count))
    return out


def stuck_rollouts(deployments: list[dict]) -> list[tuple[str, str, str]]:
    out = []
    for d in deployments:
        meta = d.get("metadata") or {}
        for cond in (d.get("status") or {}).get("conditions") or []:
            if cond.get("type") == "Progressing" and cond.get("reason") == "ProgressDeadlineExceeded":
                out.append((meta.get("namespace", ""), meta.get("name", ""), cond.get("message") or ""))
    return out


# ── putting it together ──────────────────────────────────────────────────────

@dataclass
class Evidence:
    """Everything a brief is built from (all optional but pods)."""

    pods: list = field(default_factory=list)
    events: list = field(default_factory=list)
    replicasets: list = field(default_factory=list)
    deployments: list = field(default_factory=list)
    recorded: list = field(default_factory=list)  # black-box deaths (dicts, see sniffdog.blackbox)
    recorded_events: list = field(default_factory=list)  # archived warning events
    prom_restarts: dict = field(default_factory=dict)  # (ns, pod, container) -> restarts in the window
    prom_reasons: dict = field(default_factory=dict)  # (ns, pod, container) -> last terminated reason
    history: list = field(default_factory=list)  # black-box deaths of the last 14 days (for recurrence)
    week_restarts: dict = field(default_factory=dict)  # (ns, workload) -> restarts in the last 7 days (Prometheus)


def build(ev: Evidence, since: float, now: float, namespaces: set[str] | None = None) -> tuple[list[Casualty], list]:
    """(casualties, worst first; deaths that are only worth a line in "also noticed")."""
    owners = rs_owners(ev.replicasets)
    by: dict[tuple[str, str], Casualty] = {}
    per_container: dict[tuple, dict] = defaultdict(dict)  # (ns, pod, container) -> source -> count
    times: dict[tuple, list[float]] = defaultdict(list)

    def cas(ns: str, kind: str, name: str) -> Casualty:
        key = (ns, name)
        if key not in by:
            by[key] = Casualty(ns, name, kind)
        return by[key]

    def note(c: Casualty, d: Death, source: str, count: int = 1) -> None:
        key = (c.namespace, d.pod, d.container, d.cause)
        per_container[key][source] = max(per_container[key].get(source, 0), count)
        if d.at is not None:
            times[(c.namespace, c.workload)].append(d.at)
        if d.pod and d.pod not in c.pods:
            c.pods.append(d.pod)
        if d.exit_code is not None and d.cause == "Crash":
            c.exit_code = d.exit_code
        if d.message and not c.message:
            c.message = d.message
        if d.container and not c.container:
            c.container = d.container

    def wanted(ns: str) -> bool:
        return namespaces is None or ns in namespaces

    # 1. the black box: exact
    for r in ev.recorded:
        ns = r.get("namespace", "")
        if not wanted(ns) or (r.get("finished") or r.get("at") or 0) < since:
            continue
        c = cas(ns, r.get("kind") or "Deployment", r.get("workload") or workload_of_pod_name(r.get("pod", "")))
        cause = _cause_of(r.get("reason") or "")
        d = Death(r.get("finished") or r.get("at"), r.get("pod", ""), r.get("container", ""), cause,
                  r.get("exit_code"), r.get("message") or "", "blackbox", r.get("restart_count"))
        key = (ns, d.pod, d.container, cause)
        per_container[key]["blackbox"] = per_container[key].get("blackbox", 0) + 1
        if d.at is not None:
            times[(ns, c.workload)].append(d.at)
        if d.pod and d.pod not in c.pods:
            c.pods.append(d.pod)
        if d.exit_code is not None and cause == "Crash":
            c.exit_code = d.exit_code
        c.container = c.container or d.container
        c.message = c.message or d.message
        c.image = c.image or r.get("image") or ""
        if r.get("logs") and not c.last_words:
            c.last_words, c.words_source = list(r["logs"]), "blackbox"
        lim = ((r.get("resources") or {}).get("limits") or {}).get("memory")
        if lim and c.memory_limit_mi is None:
            c.memory_limit_mi = mebibytes(lim)

    # 2. the API, now
    lower_pods: set[tuple[str, str]] = set()
    for pod in ev.pods:
        meta = pod.get("metadata") or {}
        ns = meta.get("namespace", "")
        if not wanted(ns):
            continue
        deaths, states, lower = deaths_from_pod(pod, since, now)
        if not deaths and not states:
            continue
        kind, name = owner_of(pod, owners)
        c = cas(ns, kind, name)
        counted: Counter = Counter()
        for d in deaths:
            counted[(d.pod, d.container, d.cause)] += 1
        for d in deaths:
            note(c, d, "api", counted[(d.pod, d.container, d.cause)])
        if lower:
            lower_pods.add((ns, meta.get("name", "")))
        if states:
            c.still_dying = True
            c.dying_now = c.dying_now or states[0][0]
            if states[0][1] and not c.message:
                c.message = states[0][1][:240]
        spec_c = next((x for x in (pod.get("spec") or {}).get("containers") or []
                       if not c.container or x.get("name") == c.container), None)
        if spec_c:
            c.image = c.image or spec_c.get("image") or ""
            lim = ((spec_c.get("resources") or {}).get("limits") or {}).get("memory")
            if lim and c.memory_limit_mi is None:
                c.memory_limit_mi = mebibytes(lim)

    # 3. events that remain (and those the black box archived)
    for ns, kind, name, d, count in deaths_from_events(list(ev.events) + list(ev.recorded_events), since):
        if not wanted(ns) or kind != "Pod":
            continue
        c = cas(ns, "Deployment", workload_of_pod_name(name))
        note(c, d, "event", count)
    for ns, name, msg in stuck_rollouts(ev.deployments):
        if not wanted(ns):
            continue
        c = cas(ns, "Deployment", name)
        note(c, Death(now, "", cause="RolloutStuck", message=msg[:240]), "api")
        c.still_dying = True
        c.dying_now = c.dying_now or "ProgressDeadlineExceeded"

    # 4. Prometheus: restarts of pods the API has forgotten
    for (ns, pod, container), n in ev.prom_restarts.items():
        n = int(round(n))
        if n < 1 or not wanted(ns):
            continue
        reason = _cause_of(ev.prom_reasons.get((ns, pod, container)) or "")
        key = (ns, pod, container, reason)
        if not any(k[:3] == (ns, pod, container) for k in per_container):
            c = cas(ns, "Deployment", workload_of_pod_name(pod))
            if pod not in c.pods:
                c.pods.append(pod)
            c.container = c.container or container
        per_container[key]["prometheus"] = max(per_container[key].get("prometheus", 0), n)

    # counts: per container, the best source wins; never add sources together (they see the same deaths)
    for (ns, pod, container, cause), sources in per_container.items():
        c = by.get((ns, _workload_for(by, ns, pod)))
        if c is None:
            continue
        n = max(sources.values())
        c.causes[cause] = c.causes.get(cause, 0) + n
        c.deaths += n
        if (ns, pod) in lower_pods and "blackbox" not in sources and "prometheus" not in sources:
            c.lower_bound = True
    for key, c in by.items():
        ts_ = times.get(key) or []
        c.first, c.last = (min(ts_), max(ts_)) if ts_ else (None, None)
        if not c.causes and c.still_dying:
            c.causes[_cause_of(c.dying_now)] = 0
    serious = sorted((c for c in by.values() if c.serious), key=Casualty.severity)
    minor = sorted((c for c in by.values() if not c.serious), key=lambda c: -(c.last or 0))
    for c in serious:
        c.recurrence = recurrence(c, ev.history, ev.week_restarts, now)
        c.next_step, c.next_note = next_step(c)
    return serious, minor


def _workload_for(by: dict, ns: str, pod: str) -> str:
    for (n, w), c in by.items():
        if n == ns and pod in c.pods:
            return w
    return workload_of_pod_name(pod)


def _cause_of(reason: str) -> str:
    if reason == "OOMKilled" or reason == "OOMKilling":
        return "OOMKilled"
    if reason in PULL or reason == "ImagePull":
        return "ImagePull"
    if reason in CONFIG or reason == "ConfigError":
        return "ConfigError"
    if reason in ("Evicted", "Unschedulable", "RolloutStuck"):
        return reason
    if reason == "ProgressDeadlineExceeded":
        return "RolloutStuck"
    return "Crash"


def mebibytes(q) -> float | None:
    try:
        from .executors import parse_quantity

        return parse_quantity(str(q)) / 1024 ** 2
    except (ValueError, ImportError):
        return None


# ── what changed before it ───────────────────────────────────────────────────

def change_before(c: Casualty, replicasets: list[dict], window_hours: float = 6.0) -> dict:
    """The rollout that came closest before the first death, as words ({} when it is not a Deployment)."""
    if c.kind != "Deployment":
        return {}
    mine = []
    for rs in replicasets:
        meta = rs.get("metadata") or {}
        if meta.get("namespace") != c.namespace:
            continue
        if not any(r.get("kind") == "Deployment" and r.get("name") == c.workload
                   for r in meta.get("ownerReferences") or []):
            continue
        rev = (meta.get("annotations") or {}).get("deployment.kubernetes.io/revision")
        created = ts(meta.get("creationTimestamp"))
        if rev and created:
            mine.append((int(rev), created, rs))
    if not mine:
        return {}
    mine.sort()
    first = c.first or c.last
    if first is None:
        return {}
    before = [m for m in mine if m[1] <= first + 1]
    if not before:
        return {}
    rev, created, rs = before[-1]
    gap = first - created
    if gap > window_hours * 3600:
        return {"nothing": True, "hours": window_hours,
                "words": [f"nothing in the {window_hours:g} hours before the first"]}
    older = [m for m in mine if m[0] < rev]
    if not older:
        return {"revision": rev, "minutes_before": gap / 60, "words": ["first rollout of this Deployment"]}
    from .undo import describe_template

    prev = older[-1][2]
    words = describe_template((prev.get("spec") or {}).get("template") or {}, (rs.get("spec") or {}).get("template")
                              or {})
    return {"revision": rev, "previous_revision": older[-1][0], "minutes_before": gap / 60, "words": words}


# ── what it looked like before it died ───────────────────────────────────────

BLOCKS = "▁▂▃▄▅▆▇█"


def sparkline(values: list[float | None], *, plain: bool = False, width: int = 16) -> str:
    """A series as block characters (or `_.-=#` when the console cannot show blocks). Gaps are spaces."""
    vals = [v for v in values if v is not None]
    if not vals:
        return ""
    if len(values) > width:  # keep the shape, drop resolution
        step = len(values) / width
        values = [max((x for x in values[int(i * step):int((i + 1) * step)] if x is not None), default=None)
                  for i in range(width)]
    lo, hi = min(vals), max(vals)
    chars = "_.-=#" if plain else BLOCKS
    out = []
    for v in values:
        if v is None:
            out.append(" ")
        elif hi == lo:
            out.append(chars[len(chars) // 2])
        else:
            out.append(chars[min(len(chars) - 1, int((v - lo) / (hi - lo) * (len(chars) - 1) + 0.5))])
    return "".join(out)


def memory_story(series: list[float | None], limit_mi: float | None) -> dict:
    vals = [v for v in series if v is not None]
    if not vals:
        return {}
    peak = max(vals)
    out = {"series": [round(v, 1) if v is not None else None for v in series], "peak_mi": round(peak, 1),
           "limit_mi": round(limit_mi, 1) if limit_mi else None}
    if limit_mi:
        out["peak_pct"] = round(100 * peak / limit_mi, 1)
    if len(vals) >= 4:
        third = max(1, len(vals) // 3)
        start, end = sum(vals[:third]) / third, sum(vals[-third:]) / third
        out["trend"] = "rising" if end > start * 1.15 else ("flat" if abs(end - start) <= start * 0.05 else "uneven")
    return out


# ── last words ───────────────────────────────────────────────────────────────

def telling_line(lines: list[str]) -> str:
    """The line that says most: the last error-looking line near the end, else the last line."""
    tail = [ln for ln in lines if ln.strip()][-20:]
    if not tail:
        return ""
    return next((ln for ln in reversed(tail) if ERRORISH.search(ln)), tail[-1])


# ── has this happened before ─────────────────────────────────────────────────

def recurrence(c: Casualty, history: list[dict], week_restarts: dict, now: float) -> str:
    days, nights = set(), set()
    for r in history:
        if r.get("namespace") != c.namespace or (r.get("workload") or workload_of_pod_name(r.get("pod", ""))) \
                != c.workload:
            continue
        at = r.get("finished") or r.get("at")
        if not at or now - at > 7 * 86400:
            continue
        local = _dt.datetime.fromtimestamp(at)
        day = local.date() if local.hour >= 12 else (local - _dt.timedelta(hours=12)).date()
        days.add(local.date())
        if local.hour < 7 or local.hour >= 22:
            nights.add(day)
    if len(nights) >= 2 and len(nights) >= len(days) * 0.6:
        return f"{_ordinal(len(nights))} night this week"
    if len(days) >= 2:
        return f"on {len(days)} of the last 7 days"
    n = week_restarts.get((c.namespace, c.workload))
    if n and n > c.deaths:
        return f"{int(n)} restarts in the last 7 days"
    return ""


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


# ── what to do next ──────────────────────────────────────────────────────────

def next_step(c: Casualty, *, metrics: bool = False) -> tuple[str, str]:
    """(one command, a short note) chosen by cause, handing off to the Sniffdog feature that fits. No model is
    called: this works with nothing configured.

    Still dying right after a change: stop the bleeding first (roll back, under an undo timer). Died after a
    change but recovered: reproduce it in a sandbox. Out of memory with a known limit and metrics: let `tune` find
    the smallest limit that stops the kills, on copies taking live traffic."""
    ns, w = c.namespace, c.workload
    pod = c.pods[0] if c.pods else ""
    change = c.change or {}
    words = list(change.get("words") or []) if not change.get("nothing") else []
    by_us = change.get("sniffdog") or {}
    changed = bool(words or by_us)
    image_change = next((x for x in words if x.startswith("image ")), "")
    since = (" since " + image_change.split("→")[-1].strip().split(" ")[0]) if image_change else ""
    deployment = c.kind == "Deployment"
    cause = c.cause
    if deployment and c.still_dying and changed and cause in ("Crash", "OOMKilled", "ConfigError", "RolloutStuck"):
        if by_us.get("tool") == "try" and by_us.get("fate") in ("", "armed"):
            return (f"sniffdog try undo {by_us['ref']}", "it is still on its undo timer: this puts it back now")
        what = (f"puts back what {by_us['ref']} changed ({', '.join(by_us.get('words') or [])[:80]}), "
                if by_us.get("tool") == "try" else "rolls back to the previous revision ")
        return (f"sniffdog try -- kubectl -n {ns} rollout undo deploy/{w}",
                what + "under an undo timer, so the rollback can be undone too")
    if cause == "OOMKilled":
        if deployment and metrics and c.memory_limit_mi:
            lim = c.memory_limit_mi
            sizes = ",".join(f"{_round_mi(lim * f)}Mi" for f in (1.0, 1.25, 1.5))
            return (f"sniffdog tune {ns}/{w} --memory {sizes} --goal smallest",
                    "finds the smallest limit that stops the kills, on copies taking live traffic")
        return f'sniffdog ask "why is {ns}/{w} OOMKilled{since}?"', ""
    if cause == "ImagePull":
        img = c.image or "its image"
        return (f"kubectl -n {ns} describe pod {pod}" if pod else f"kubectl -n {ns} get pods",
                f"check that {img} exists and that the cluster may pull it (tag, registry login, imagePullSecrets)")
    if cause == "ConfigError":
        return (f"kubectl -n {ns} describe pod {pod}" if pod else f"kubectl -n {ns} get pods",
                "usually a Secret or ConfigMap (or one of its keys) that the pod refers to does not exist")
    if cause == "Unschedulable":
        return (f"kubectl -n {ns} describe pod {pod}" if pod else f"kubectl -n {ns} get pods",
                f"the scheduler says: {c.message}" if c.message else "")
    if cause == "Evicted":
        return f'sniffdog ask "why are {ns}/{w} pods being evicted?"', c.message
    if cause == "RolloutStuck":
        return (f"sniffdog try -- kubectl -n {ns} rollout undo deploy/{w}",
                "rolls back to the previous revision with an undo timer, so it can be undone too")
    if deployment and changed:
        return (f"sniffdog sandbox {ns}/{w}",
                "a walled copy to re-apply the change in and watch it fail, without touching production")
    code = f" with exit {c.exit_code}" if c.exit_code not in (None, 0) else ""
    return f'sniffdog ask "why does {ns}/{w} crash{code}{since}?"', ""


def _round_mi(x: float) -> int:
    """Memory sizes a person would type: multiples of 32Mi."""
    return max(32, int(round(x / 32.0)) * 32)

# ── also noticed ─────────────────────────────────────────────────────────────

def also_noticed(minor: list[Casualty], events: list[dict], casualty_refs: set[str], since: float,
                 top: int = 3) -> list[str]:
    lines: list[tuple[int, str]] = []
    for c in minor:
        lines.append((c.deaths, f"{c.ref} restarted {_times(max(1, c.deaths))}"
                                f"{f' (exit {c.exit_code})' if c.exit_code not in (None, 0) else ''}"))
    grouped: Counter = Counter()
    sample: dict = {}
    for e in events:
        if e.get("type") != "Warning":
            continue
        last = ts(e.get("lastTimestamp")) or ts(e.get("eventTime"))
        if last is None or last < since:
            continue
        obj = e.get("involvedObject") or {}
        ns = obj.get("namespace") or (e.get("metadata") or {}).get("namespace", "")
        w = workload_of_pod_name(obj.get("name", "")) if obj.get("kind") == "Pod" else obj.get("name", "")
        if f"{ns}/{w}" in casualty_refs or e.get("reason") in ("Evicted", "OOMKilling", "FailedScheduling", "BackOff"):
            continue
        key = (e.get("reason") or "?", f"{ns}/{w}")
        grouped[key] += int(e.get("count") or 1)
        sample.setdefault(key, (e.get("message") or "")[:90])
    for (reason, ref), n in grouped.items():
        lines.append((n, f"{reason} ×{n} on {ref}: {sample[(reason, ref)]}"))
    lines.sort(key=lambda x: -x[0])
    return [text for _, text in lines[:top]]
