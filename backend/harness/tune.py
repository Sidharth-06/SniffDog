"""Live tuning: which value of one setting is best, measured on real traffic.

``sniffdog tune shop/checkout --env POOL_SIZE=10,20,40 --goal p99_latency`` runs one copy of the workload per
value, plus one unchanged copy, side by side behind the workload's Service. Every copy is the same age and serves
the same traffic at the same moment, so anything that moves all of them (a traffic peak, a slow database) cancels
out of each comparison against the unchanged copy.

The statistics are the controlled test's (``causal``): paired readings per setting against the unchanged copy,
batched, judged with a confidence sequence that stays valid however often it is looked at. With several settings
and several metrics, the 5% error budget is split evenly across every judgement made (Bonferroni), so trying four
values is not four chances to find a winner by luck.

Decisions per setting:
* hurt  : a guard is confidently worse than unchanged by more than the margin, or a copy crash-loops or is
          OOMKilled. Its copy is removed at once; the others carry on.
* better: the goal is confidently better than unchanged by at least the minimum effect.
* no better: a benefit of that size is ruled out.
* can't tell: neither, by the end.

``--goal smallest`` (memory or CPU limits) asks a different question: what is the smallest size that does no harm?
A size is *safe* only when every guard's interval rules out being worse by more than the margin (non-inferiority),
after enough batches, and its copy never restarted. Not enough data is "couldn't tell", never "safe".

Everything takes its clients and its clock as arguments; nothing prints.
"""

from __future__ import annotations

import copy
import math
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from typing import Callable

from .causal import CONFIRMED, HARM, REFUTED, CausalConfig, add_pair, clone_blockers, judge, new_series
from .contract import Comparator
from .executors import _api_dict, parse_quantity
from .prometheus import k8s_entity_id

TUNE_LABEL = "sniffdog.io/tune"
ARM_LABEL = "sniffdog.io/tune-arm"
MANAGED = {"app.kubernetes.io/managed-by": "sniffdog"}

DIRECTIONS = {"p99_latency": "down", "error_rate": "down", "memory_usage": "down", "memory_working_set": "down",
              "cpu_usage": "down", "cpu_throttled_pct": "down", "restart_count": "down", "readiness_failures": "down",
              "requests_per_second": "up"}
DEFAULT_GUARDS = ("error_rate", "p99_latency")  # restarts and OOM kills are watched on the pods themselves
UNITS = {"p99_latency": "ms", "error_rate": "%", "memory_usage": "% of limit", "memory_working_set": "Mi",
         "cpu_usage": "% of limit", "cpu_throttled_pct": "% throttled", "requests_per_second": "req/s"}

HURT, BETTER, NO_BETTER, CANT_TELL, MEASURING, STARTING, SAFE, NOT_SAFE = (
    "hurt", "better", "no better", "can't tell", "measuring", "starting", "safe", "not safe")

MAX_SETTINGS = 4


# ── what is being tried ──────────────────────────────────────────────────────

@dataclass
class Setting:
    dimension: str  # env | memory | cpu
    name: str  # env variable name, or "memory"/"cpu"
    value: str
    slug: str = ""
    same_as_now: bool = False

    @property
    def label(self) -> str:
        return f"{self.name}={self.value}" if self.dimension == "env" else f"{self.dimension} {self.value}"


def parse_settings(env: str | None, memory: str | None, cpu: str | None) -> list[Setting]:
    """Exactly one dimension, 2 to 4 distinct values. Raises ValueError with a sentence."""
    given = [(d, v) for d, v in (("env", env), ("memory", memory), ("cpu", cpu)) if v]
    if len(given) != 1:
        raise ValueError("tune one setting at a time: give exactly one of --env NAME=a,b,c, --memory a,b,c or "
                         "--cpu a,b,c")
    dim, raw = given[0]
    name = dim
    if dim == "env":
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_.-]*)=(.+)", raw.strip())
        if not m:
            raise ValueError("--env takes NAME=a,b,c, e.g. --env POOL_SIZE=10,20,40")
        name, raw = m.group(1), m.group(2)
    values = [v.strip() for v in raw.split(",") if v.strip()]
    if len(set(values)) != len(values):
        raise ValueError("each value once, please: the same value twice would be compared with itself")
    if not 2 <= len(values) <= MAX_SETTINGS:
        raise ValueError(f"give 2 to {MAX_SETTINGS} values (each one is a copy taking live traffic)")
    if dim in ("memory", "cpu"):
        for v in values:
            try:
                q = quantity(dim, v)
            except ValueError:
                raise ValueError(f"'{v}' is not a {dim} quantity (e.g. "
                                 f"{'256Mi, 512Mi, 1Gi' if dim == 'memory' else '250m, 500m, 1'})") from None
            if q <= 0:
                raise ValueError(f"{dim} {v} is too small to run anything")
        values.sort(key=lambda v: quantity(dim, v))
    return [Setting(dim, name, v, slug=str(i + 1)) for i, v in enumerate(values)]


def quantity(dimension: str, value: str) -> float:
    """Memory in bytes, CPU in millicores."""
    v = str(value).strip()
    if dimension == "cpu":
        if v.endswith("m"):
            return float(v[:-1])
        return float(v) * 1000
    return float(parse_quantity(v))


def parse_goal(goal: str) -> tuple[str, str]:
    """('smallest', '') or (metric, 'down'|'up')."""
    g = (goal or "").strip()
    if g == "smallest":
        return "smallest", ""
    metric, _, direction = g.partition(":")
    direction = direction or DIRECTIONS.get(metric, "")
    if direction not in ("down", "up"):
        raise ValueError(f"say which way is better for {metric}: --goal {metric}:down or --goal {metric}:up")
    return metric, direction


def comparator(direction: str) -> Comparator:
    return Comparator.DROP_PCT if direction == "down" else Comparator.RISE_PCT


# ── the workload as it is ────────────────────────────────────────────────────

def container_of(dep: dict, wanted: str | None) -> tuple[dict | None, list[str]]:
    cs = ((dep.get("spec") or {}).get("template") or {}).get("spec", {}).get("containers") or []
    names = [c.get("name", "") for c in cs]
    if wanted:
        return next((c for c in cs if c.get("name") == wanted), None), names
    return (cs[0] if len(cs) == 1 else None), names


def current_value(container: dict, setting: Setting) -> tuple[str | None, str]:
    """(the value now, or None; a note). An env value set from a Secret or ConfigMap is never resolved."""
    if setting.dimension == "env":
        e = next((x for x in container.get("env") or [] if x.get("name") == setting.name), None)
        if e is None:
            if container.get("envFrom"):
                return None, "may be set by envFrom (not read)"
            return None, "not set"
        vf = e.get("valueFrom") or {}
        if vf.get("secretKeyRef"):
            return None, "set from a secret"
        if vf.get("configMapKeyRef"):
            return None, "set from a configmap"
        if vf:
            return None, "set from the pod's own fields"
        return str(e.get("value", "")), ""
    limits = (container.get("resources") or {}).get("limits") or {}
    v = limits.get(setting.dimension)
    return (str(v), "") if v else (None, "no limit")


def mark_same(settings: list[Setting], now: str | None) -> None:
    for s in settings:
        if now is None:
            continue
        if s.dimension == "env":
            s.same_as_now = s.value == now
        else:
            try:
                s.same_as_now = math.isclose(quantity(s.dimension, s.value), quantity(s.dimension, now))
            except ValueError:
                pass


# ── the copies ───────────────────────────────────────────────────────────────

def new_id() -> str:
    return "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(4))


def arm_name(deployment: str, tune_id: str, slug: str) -> str:
    """`checkout-tuab3k1`: its pods (`checkout-tuab3k1-<hash>-<x>`) have three segments after `checkout-`, so the
    original's two-segment pod pattern never matches them, and each copy's pattern matches only its own pods."""
    tail = f"-tu{tune_id}{slug}"
    return deployment[: 47 - len(tail)] + tail


def arm_bodies(dep: dict, tune_id: str, settings: list[Setting], container: str) -> list[tuple[str, str, dict]]:
    """[(slug, name, body)]: the unchanged copy ("0") first, then one per setting."""
    src = _api_dict(dep)
    meta = src.get("metadata") or {}
    out = []
    for slug, setting in [("0", None), *[(s.slug, s) for s in settings]]:
        spec = copy.deepcopy(src["spec"])
        marks = {TUNE_LABEL: tune_id, ARM_LABEL: slug}
        tmeta = spec["template"].setdefault("metadata", {})
        # the original pod labels stay, so the Service sends each copy live traffic
        tmeta["labels"] = {**(tmeta.get("labels") or {}), **marks}
        sel = spec.get("selector") or {}
        spec["selector"] = {**sel, "matchLabels": {**(sel.get("matchLabels") or {}), **marks}}
        spec["replicas"] = 1
        spec.pop("paused", None)
        spec.pop("revisionHistoryLimit", None)
        if setting is not None:
            apply_setting(spec["template"]["spec"], container, setting)
        name = arm_name(meta.get("name", ""), tune_id, slug)
        out.append((slug, name, {
            "apiVersion": "apps/v1", "kind": "Deployment",
            # not the original's metadata labels: a GitOps controller would adopt or prune the copy
            "metadata": {"name": name, "namespace": meta.get("namespace"),
                         "labels": {**marks, **MANAGED},
                         "annotations": {"sniffdog.io/source-deployment": meta.get("name", ""),
                                         "sniffdog.io/purpose": ("live tuning copy: "
                                                                 + ("unchanged" if setting is None else setting.label)
                                                                 + "; safe to delete")}},
            "spec": spec}))
    return out


def apply_setting(pod_spec: dict, container: str, setting: Setting) -> None:
    c = next((x for x in pod_spec.get("containers") or [] if x.get("name") == container), None)
    if c is None:
        raise ValueError(f"container {container!r} not found")
    if setting.dimension == "env":
        env = [e for e in c.get("env") or [] if e.get("name") != setting.name]
        env.append({"name": setting.name, "value": setting.value})
        c["env"] = env
        return
    res = c.setdefault("resources", {})
    limits = res.setdefault("limits", {})
    limits[setting.dimension] = setting.value
    req = (res.get("requests") or {}).get(setting.dimension)
    if req and quantity(setting.dimension, req) > quantity(setting.dimension, setting.value):
        res["requests"][setting.dimension] = setting.value  # a request above its limit is rejected


# ── measuring ────────────────────────────────────────────────────────────────

@dataclass
class Config:
    seconds: float = 600.0
    poll_interval: float = 15.0
    warmup_seconds: float = 60.0
    ready_timeout_seconds: float = 300.0
    margin: float = 0.05
    min_effect: float = 0.02
    batch_seconds: float = 60.0
    min_batches: int = 3
    restart_limit: int = 2  # restarts of a copy beyond the unchanged copy's that count as harm


@dataclass
class Arm:
    slug: str
    name: str
    entity: str
    setting: Setting | None = None
    state: str = STARTING
    reason: str = ""
    ready: bool = False
    removed: bool = False
    restarts: int = 0
    oom: bool = False
    now: dict = field(default_factory=dict)  # metric -> latest value
    series: dict = field(default_factory=dict)  # metric -> causal series against the unchanged copy
    judged: dict = field(default_factory=dict)  # metric -> Judgement dict


@dataclass
class Plan:
    namespace: str
    deployment: str
    container: str
    tune_id: str
    settings: list[Setting]
    goal: str  # metric or "smallest"
    direction: str
    guards: list[str]
    current: str | None
    current_note: str
    replicas: int
    arms: list[Arm] = field(default_factory=list)
    current_request: str | None = None  # memory/cpu: what is reserved now (the saving is counted against it)

    def alpha(self) -> float:
        """5% split evenly across every judgement made: each setting, on the goal and on each guard."""
        metrics = len(self.guards) + (0 if self.goal == "smallest" else 1)
        return 0.05 / max(1, len(self.settings) * max(1, metrics))

    def traffic_share(self) -> float:
        return 1.0 / (self.replicas + len(self.settings) + 1)


class Tuner:
    """Runs one tune. ``apps``/``core`` are Kubernetes clients (or fakes); ``read(entity, metric)`` reads a metric."""

    def __init__(self, plan: Plan, apps, core, read: Callable[[str, str], float | None], cfg: Config | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 on_tick: Callable[["Tuner"], None] | None = None) -> None:
        self.plan, self.apps, self.core, self.read = plan, apps, core, read
        self.cfg = cfg or Config()
        self.clock, self.sleep = clock, sleep
        self.on_tick = on_tick or (lambda t: None)
        self.causal = CausalConfig(alpha=plan.alpha(), batch_seconds=self.cfg.batch_seconds,
                                   min_batches=self.cfg.min_batches, harm_margin=self.cfg.margin,
                                   min_effect=self.cfg.min_effect)
        self.started = 0.0
        self.ready_at: float | None = None
        self.measure_until = 0.0
        self.phase = "creating copies"
        self.unchanged: Arm | None = None
        self.stopped_early = False

    # the copies' lifecycle
    def create(self, dep: dict) -> None:
        bodies = arm_bodies(dep, self.plan.tune_id, self.plan.settings, self.plan.container)
        by_slug = {s.slug: s for s in self.plan.settings}
        self.plan.arms = [Arm(slug, name, k8s_entity_id(self.plan.namespace, name), by_slug.get(slug))
                          for slug, name, _ in bodies]
        self.unchanged = self.plan.arms[0]
        for arm in self.plan.arms:
            for m in self._metrics():
                arm.series[m] = new_series()
        for _, _, body in bodies:  # together, so every copy is the same age
            self.apps.create_namespaced_deployment(self.plan.namespace, body)

    def dry_run(self, dep: dict) -> list[str]:
        problems = []
        for _, name, body in arm_bodies(dep, self.plan.tune_id, self.plan.settings, self.plan.container):
            try:
                self.apps.create_namespaced_deployment(self.plan.namespace, body, dry_run="All")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{name}: {str(getattr(exc, 'reason', '') or exc).splitlines()[0][:200]}")
        return problems

    def remove(self, arm: Arm) -> str:
        if arm.removed:
            return ""
        try:
            self.apps.delete_namespaced_deployment(arm.name, self.plan.namespace, propagation_policy="Background")
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) != 404:
                return f"could not remove {arm.name}: {str(exc).splitlines()[0][:120]}"
        arm.removed = True
        return f"removed {arm.name}"

    def cleanup(self) -> list[str]:
        return [x for x in (self.remove(a) for a in self.plan.arms) if x]

    # readings
    def _metrics(self) -> list[str]:
        return list(dict.fromkeys(([] if self.plan.goal == "smallest" else [self.plan.goal]) + self.plan.guards))

    def _pods(self, arm: Arm) -> list[dict]:
        try:
            sel = f"{TUNE_LABEL}={self.plan.tune_id},{ARM_LABEL}={arm.slug}"
            return _api_dict(self.core.list_namespaced_pod(self.plan.namespace, label_selector=sel)).get("items") or []
        except Exception:  # noqa: BLE001
            return []

    def _pod_health(self, arm: Arm) -> tuple[bool, int, bool, str]:
        """(available, restarts, OOMKilled, waiting reason)."""
        ready, restarts, oom, waiting = False, 0, False, ""
        for pod in self._pods(arm):
            st = pod.get("status") or {}
            for c in st.get("containerStatuses") or []:
                restarts += c.get("restartCount") or 0
                ready |= bool(c.get("ready"))
                if ((c.get("lastState") or {}).get("terminated") or {}).get("reason") == "OOMKilled":
                    oom = True
                w = ((c.get("state") or {}).get("waiting") or {})
                if w.get("reason"):
                    waiting = w["reason"] + (f" ({w['message'][:120]})" if w.get("message") else "")
        return ready, restarts, oom, waiting

    def _stop(self, arm: Arm, state: str, reason: str) -> None:
        arm.state, arm.reason = state, reason
        self.remove(arm)

    # the run
    def run(self, dep: dict) -> "Result":
        self.started = self.clock()
        self.create(dep)
        try:
            self._wait_ready()
            if self.unchanged is not None and not self.unchanged.ready:
                return self.result()
            self.phase = "warming up"
            self._wait(self.cfg.warmup_seconds)
            self.phase = "measuring"
            self.measure_until = self.started + self.cfg.seconds
            while self.clock() < self.measure_until:
                self._poll()
                self.on_tick(self)
                if all(a.state not in (MEASURING, STARTING) for a in self._setting_arms()):
                    self.stopped_early = True
                    break
                self.sleep(self.cfg.poll_interval)
            self._finish_states()
            return self.result()
        finally:
            self.phase = "removing copies"
            self.on_tick(self)

    def _setting_arms(self) -> list[Arm]:
        return [a for a in self.plan.arms if a.setting is not None]

    def _wait(self, seconds: float) -> None:
        until = self.clock() + seconds
        while self.clock() < until:
            self.on_tick(self)
            self.sleep(min(self.cfg.poll_interval, max(0.0, until - self.clock())) or 0.01)

    def _wait_ready(self) -> None:
        self.phase = "waiting for the copies to serve traffic"
        deadline = self.clock() + self.cfg.ready_timeout_seconds
        while True:
            pending = []
            for arm in self.plan.arms:
                if arm.ready or arm.removed:
                    continue
                ready, restarts, oom, waiting = self._pod_health(arm)
                if ready:
                    arm.ready, arm.state = True, MEASURING
                elif arm.setting is not None and (oom or restarts >= 2):
                    self._stop(arm, HURT, "could not start: " + ("OOMKilled" if oom else waiting or "keeps crashing"))
                else:
                    arm.reason = waiting
                    pending.append(arm)
            self.on_tick(self)
            if not pending:
                return
            if self.clock() >= deadline:
                for arm in pending:
                    why = f"never became ready{': ' + arm.reason if arm.reason else ''}"
                    if arm is self.unchanged:
                        arm.state, arm.reason = HURT, why
                    else:
                        self._stop(arm, HURT, why)
                return
            self.sleep(min(10.0, self.cfg.poll_interval))

    def _poll(self) -> None:
        u = self.unchanged
        assert u is not None
        batch = self.causal.batch_size(self.cfg.poll_interval)
        _, u_restarts, _, _ = self._pod_health(u)
        u.restarts = u_restarts
        u.now = {m: self.read(u.entity, m) for m in self._metrics()}
        for arm in self._setting_arms():
            if arm.state not in (MEASURING,):
                continue
            ready, restarts, oom, waiting = self._pod_health(arm)
            arm.restarts = restarts
            if oom:
                self._stop(arm, HURT, "its copy was OOMKilled")
                continue
            if restarts - u_restarts >= self.cfg.restart_limit:
                self._stop(arm, HURT, f"its copy restarted {restarts} times"
                                      + (f" ({waiting})" if waiting else ""))
                continue
            arm.now = {m: self.read(arm.entity, m) for m in self._metrics()}
            for m in self._metrics():
                t, c = arm.now.get(m), u.now.get(m)
                if t is not None and c is not None:  # a reading missing on either side is skipped, never guessed
                    add_pair(arm.series[m], t, c, batch)
            self._decide(arm)

    def _judge(self, arm: Arm, metric: str):
        direction = self.plan.direction if metric == self.plan.goal else DIRECTIONS.get(metric, "down")
        j = judge(arm.series[metric], comparator(direction), self.cfg.min_effect * 100, self.causal)
        arm.judged[metric] = j.to_dict()
        return j

    def _decide(self, arm: Arm) -> None:
        for g in self.plan.guards:
            if self._judge(arm, g).decision == HARM:
                self._stop(arm, HURT, f"hurt {g.replace('_', ' ')}")
                return
        if self.plan.goal == "smallest":
            return  # decided at the end: safety needs the whole run
        j = self._judge(arm, self.plan.goal)
        if j.decision == CONFIRMED:
            arm.state = BETTER
        elif j.decision == REFUTED:
            arm.state = NO_BETTER
        elif j.decision == HARM:
            arm.state, arm.reason = NO_BETTER, f"{self.plan.goal.replace('_', ' ')} is worse"

    def _finish_states(self) -> None:
        for arm in self._setting_arms():
            if arm.state != MEASURING:
                continue
            if self.plan.goal == "smallest":
                arm.state = self.safety(arm)
            else:
                arm.state = CANT_TELL

    def safety(self, arm: Arm) -> str:
        """SAFE only when every guard's interval rules out harm beyond the margin, with enough batches."""
        if not self.plan.guards:
            return CANT_TELL
        for g in self.plan.guards:
            j = self._judge(arm, g)
            if j.lower is None or j.batches < self.cfg.min_batches:
                return CANT_TELL
            if j.upper is not None and j.upper < -self.cfg.margin:
                return NOT_SAFE
            if j.lower <= -self.cfg.margin:
                return CANT_TELL
        return SAFE

    def result(self) -> "Result":
        return decide(self.plan, self.cfg, self)


# ── the answer ───────────────────────────────────────────────────────────────

@dataclass
class Result:
    outcome: str  # winner | none | cant_tell | failed
    winner: str | None = None  # slug
    sentence: str = ""
    details: list[str] = field(default_factory=list)
    rollout: str = ""
    frees: str = ""
    indistinguishable: list[str] = field(default_factory=list)
    noise_warning: str = ""
    limits: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _pct(x: float | None) -> str:
    return "?" if x is None else f"{abs(x) * 100:.0f}%"


def _distance(plan: Plan, s: Setting) -> float:
    if plan.current is None:
        return float(s.slug)
    try:
        return abs(float(quantity(s.dimension, s.value)) - float(quantity(s.dimension, plan.current))) \
            if s.dimension != "env" else abs(float(s.value) - float(plan.current))
    except ValueError:
        return 0.0 if s.value == plan.current else 1.0


def decide(plan: Plan, cfg: Config, tuner: Tuner) -> Result:
    arms = [a for a in plan.arms if a.setting is not None]
    u = tuner.unchanged
    if u is None or not u.ready:
        return Result("failed", sentence="The unchanged copy never started, so nothing could be compared"
                                         + (f": {u.reason}" if u and u.reason else "."))
    same = next((a for a in arms if a.setting.same_as_now), None)
    noise = ""
    if same is not None and plan.goal != "smallest" and same.state in (BETTER,):
        noise = (f"{same.setting.label} is what runs now, yet it measured better than the unchanged copy: the "
                 "test is noisier than it should be, so treat the result with care")
    if same is not None and same.state == HURT:
        noise = (f"{same.setting.label} is what runs now, yet its copy was stopped ({same.reason}): something other "
                 "than the setting differs between copies")
    if plan.goal == "smallest":
        return _decide_smallest(plan, cfg, arms, noise)
    better = [a for a in arms if a.state == BETTER and a.setting is not None]
    goal = plan.goal.replace("_", " ")
    details = [f"{a.setting.label}: {a.state}" + (f" ({a.reason})" if a.reason else "") for a in arms]
    if not better:
        any_tell = any(a.state in (NO_BETTER, HURT) for a in arms)
        if not any_tell:
            return Result("cant_tell", sentence=f"Couldn't tell: no setting was clearly better or worse on {goal} in "
                                                "the time given. A longer run (--for) or more traffic would decide it.",
                          details=details, noise_warning=noise)
        return Result("none", sentence=f"No setting beat what you have now on {goal}.", details=details,
                      noise_warning=noise)
    best = max(better, key=lambda a: a.judged[plan.goal]["effect"])
    bj = best.judged[plan.goal]
    ties = [a for a in better if a is not best and a.judged[plan.goal]["upper"] >= bj["lower"]
            and bj["upper"] >= a.judged[plan.goal]["lower"]]
    indist = []
    if ties:
        group = [best] + ties
        best = min(group, key=lambda a: _distance(plan, a.setting))  # equally good: change the least
        bj = best.judged[plan.goal]
        indist = [a.setting.label for a in group]
    word = "lower" if plan.direction == "down" else "higher"
    sentence = (f"Winner: {best.setting.label}: {goal} {_pct(bj['effect'])} {word} than now "
                f"(95% interval {_pct(bj['lower'])} to {_pct(bj['upper'])})")
    guards = [g for g in plan.guards if g in best.judged]
    sentence += ("; " + ", ".join(g.replace("_", " ") for g in guards) + " not hurt." if guards else ".")
    return Result("winner", best.slug, sentence, details, rollout_command(plan, best.setting),
                  indistinguishable=indist, noise_warning=noise, limits=limits(plan, cfg))


def _decide_smallest(plan: Plan, cfg: Config, arms: list[Arm], noise: str) -> Result:
    details = [f"{a.setting.label}: {a.state}" + (f" ({a.reason})" if a.reason else "") for a in arms]
    safe = [a for a in arms if a.state == SAFE]
    if not safe:
        if any(a.state == CANT_TELL for a in arms):
            return Result("cant_tell", sentence="Couldn't tell which size is safe: there was not enough data to rule "
                                                "out harm. Nothing is called safe without it.", details=details,
                          noise_warning=noise)
        return Result("none", sentence="No size tried was safe: each one hurt a guard or could not run.",
                      details=details, noise_warning=noise)
    best = min(safe, key=lambda a: quantity(a.setting.dimension, a.setting.value))
    frees = ""
    # what a cluster pays for is the request (reserved on a node), so savings are counted against it
    reserved = plan.current_request or plan.current
    if reserved is not None:
        dim = best.setting.dimension
        d = quantity(dim, reserved) - quantity(dim, best.setting.value)
        if d > 0:
            from .pricing import basis, monthly, usd

            unit = (lambda x: f"{x / 1024 ** 2:.0f}Mi") if dim == "memory" else (lambda x: f"{x:.0f}m CPU")
            money = monthly(memory_mib=d / 1024 ** 2 * plan.replicas) if dim == "memory" else \
                monthly(cpu_millicores=d * plan.replicas)
            frees = (f"frees {unit(d)} per pod, {unit(d * plan.replicas)} across {plan.replicas} replicas: about "
                     f"{usd(money)} a month ({basis()})")
    if best.setting.same_as_now:
        sentence = f"The smallest safe size is the one you have: {best.setting.label}."
    else:
        sentence = (f"Smallest safe size: {best.setting.label}. No guard got worse by more than "
                    f"{cfg.margin:.0%} against the unchanged copy" + (f"; it {frees}." if frees else "."))
    return Result("winner", best.slug, sentence, details, rollout_command(plan, best.setting), frees=frees,
                  noise_warning=noise, limits=limits(plan, cfg))


def rollout_command(plan: Plan, s: Setting) -> str:
    base = f"sniffdog try -- kubectl -n {plan.namespace}"
    if s.dimension == "env":
        return f"{base} set env deploy/{plan.deployment} -c {plan.container} {s.name}={s.value}"
    req = ""
    if plan.current_request and quantity(s.dimension, plan.current_request) > quantity(s.dimension, s.value):
        req = f" --requests={s.dimension}={s.value}"  # the request is what is reserved, and what the saving is
    return f"{base} set resources deploy/{plan.deployment} -c {plan.container} --limits={s.dimension}={s.value}{req}"


def limits(plan: Plan, cfg: Config) -> list[str]:
    out = [f"each copy saw about {plan.traffic_share():.0%} of the traffic for {cfg.seconds / 60:.0f} minutes"]
    if plan.settings and plan.settings[0].dimension == "env":
        out.append("a setting that loads something shared (connection pools, caches) scales with the number of pods "
                   "once it is rolled out")
    out.append("a short test does not see slow effects such as leaks or the daily peak")
    return out


# ── the plan, checked before anything is created ─────────────────────────────

def plan_tune(dep: dict, services: list[dict], settings: list[Setting], goal: str, direction: str,
              guards: list[str] | None, container: str | None) -> tuple[Plan | None, list[str]]:
    """(plan, reasons it cannot run). Clone safety is the controlled test's own check."""
    meta = dep.get("metadata") or {}
    problems = list(clone_blockers(dep, services))
    c, names = container_of(dep, container)
    if c is None:
        problems.append(f"say which container with --container: it has {', '.join(names)}" if names and not container
                        else f"it has no container named {container!r} (it has {', '.join(names)})")
        return None, problems
    now, note = current_value(c, settings[0])
    mark_same(settings, now)
    if goal != "smallest" and goal in (guards or []):
        guards = [g for g in guards or [] if g != goal]
    if goal == "smallest" and settings[0].dimension == "env":
        problems.append("--goal smallest is for --memory or --cpu; for an env setting name the metric to improve")
    plan = Plan(meta.get("namespace", ""), meta.get("name", ""), c.get("name", ""), new_id(), settings, goal,
                direction, list(guards if guards is not None else DEFAULT_GUARDS), now, note,
                int((dep.get("spec") or {}).get("replicas") or 1))
    if settings[0].dimension in ("memory", "cpu"):
        req = ((c.get("resources") or {}).get("requests") or {}).get(settings[0].dimension)
        plan.current_request = str(req) if req else None
    return plan, problems


def available_metrics(read: Callable[[str, str], float | None], namespace: str, deployment: str,
                      metrics: list[str]) -> list[str]:
    ent = k8s_entity_id(namespace, deployment)
    return [m for m in metrics if read(ent, m) is not None]

