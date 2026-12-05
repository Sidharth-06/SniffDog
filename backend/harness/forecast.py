"""What is heading for trouble: memory limits and volumes that will be reached, forecast with Toto 2.0.

Toto 2.0 (Datadog, Apache-2.0) is a forecasting model trained on observability metrics. Sniffdog ships its 4M
version as ONNX inside the package (``sniffdog_models/toto2-4m.onnx``): 512 points of history in, 96 points ahead
out, at nine quantiles. On a laptop CPU it forecasts one series in under 2 ms and about 2,000 a second in batches,
so every workload is forecast, every time.

A forecast becomes a warning only when it is likely: the median path reaches the limit within the horizon. The
time is given with its range (the 90% path for the earliest, the 10% path for the latest, which may lie beyond
the horizon). Everything here is pure (numpy in, dicts out) except loading the model.
"""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

CONTEXT = 512
HORIZON = 96
LEVELS = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)
Q10, Q50, Q90 = 0, 4, 8
MODEL_FILE = "toto2-4m.onnx"


class ModelMissing(RuntimeError):
    """The bundled model is not where the installation puts it: a broken install, said as one sentence."""

    @property
    def sentence(self) -> str:
        return str(self)


def model_path() -> Path:
    """The bundled model: next to the package in a source checkout, in sniffdog_models/ in an installed wheel."""
    override = os.getenv("SNIFFDOG_FORECAST_MODEL")
    if override:
        return Path(override)
    import sniffdog

    here = Path(sniffdog.__file__).resolve().parent
    for p in (here / "models" / MODEL_FILE, here.parent / "sniffdog_models" / MODEL_FILE,
              here / "sniffdog_models" / MODEL_FILE):
        if p.is_file():
            return p
    raise ModelMissing(f"the forecaster model {MODEL_FILE} is missing from this installation. Reinstall Sniffdog "
                       "(curl -fsSL https://sniffdog.dev/install.sh | sh, or irm https://sniffdog.dev/install.ps1 | iex).")


class Toto:
    """Toto 2.0 (4M) through ONNX Runtime: (B, 512) history -> (B, 96, 9) quantiles."""

    _session = None

    @classmethod
    def session(cls):
        if cls._session is None:
            import onnxruntime as ort

            so = ort.SessionOptions()
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            so.inter_op_num_threads = 1
            so.log_severity_level = 3
            cls._session = ort.InferenceSession(str(model_path()), so, providers=["CPUExecutionProvider"])
        return cls._session

    @classmethod
    def predict(cls, contexts: np.ndarray, batch: int = 128) -> np.ndarray:
        s = cls.session()
        out = []
        for i in range(0, len(contexts), batch):
            out.append(s.run(["quantiles"], {"context": np.ascontiguousarray(contexts[i:i + batch],
                                                                              dtype=np.float32)})[0])
        q = np.concatenate(out, axis=0) if out else np.zeros((0, HORIZON, len(LEVELS)), np.float32)
        return np.sort(q, axis=2)  # quantile paths never cross


def prepare(values: list[float | None]) -> np.ndarray | None:
    """A regular series as the model's 512-point context: gaps filled forward, short history padded with its
    first value. None when there is too little history to say anything (under a sixth of the context)."""
    vals = [v for v in values if v is not None and math.isfinite(v)]
    if len(vals) < CONTEXT // 6:
        return None
    filled, last = [], vals[0]
    for v in values[-CONTEXT:]:
        last = v if v is not None and math.isfinite(v) else last
        filled.append(last)
    pad = CONTEXT - len(filled)
    return np.asarray(([filled[0]] * pad if pad > 0 else []) + filled, dtype=np.float32)


@dataclass
class Series:
    """One thing to forecast: a workload's memory against its limit, or a volume against its capacity."""

    kind: str  # memory | volume
    namespace: str
    name: str  # the workload, or the PersistentVolumeClaim
    values: list[float | None]  # regular steps, oldest first
    limit: float  # in the same unit as values
    step_seconds: float
    end: float  # timestamp of the last value
    unit: str = "Mi"
    container: str = ""
    detail: dict = field(default_factory=dict)  # e.g. the last rollout, for "since v42"


@dataclass
class Heading:
    kind: str
    namespace: str
    name: str
    container: str
    limit: float
    unit: str
    now: float  # the latest value
    peak: float  # highest in the history
    at: float  # when the median path reaches the limit
    earliest: float  # when the 90% path reaches it
    latest: float | None  # when the 10% path reaches it (None: beyond the horizon)
    slope_per_hour: float
    since: str = ""  # "since v42" when the rise began with the last rollout
    history: list = field(default_factory=list)  # the last points, for a sparkline
    next_step: str = ""
    next_note: str = ""

    @property
    def ref(self) -> str:
        return f"{self.namespace}/{self.name}"

    def to_dict(self) -> dict:
        return {**asdict(self), "ref": self.ref}


def first_crossing(path: np.ndarray, limit: float) -> int | None:
    hit = np.nonzero(path >= limit)[0]
    return int(hit[0]) if hit.size else None


def theil_sen(values: list[float | None], step_seconds: float, last: int = 288) -> float:
    """Robust trend in units per hour over the last points (the median of pairwise slopes; one spike can't move it)."""
    pts = [(i, v) for i, v in enumerate(values[-last:]) if v is not None]
    if len(pts) < 8:
        return 0.0
    idx = np.linspace(0, len(pts) - 1, min(len(pts), 120)).astype(int)
    sub = [pts[i] for i in idx]
    slopes = [(b[1] - a[1]) / (b[0] - a[0]) for k, a in enumerate(sub) for b in sub[k + 1:] if b[0] != a[0]]
    return float(np.median(slopes)) * 3600 / step_seconds if slopes else 0.0


def heading_for_trouble(series: list[Series], now: float) -> list[Heading]:
    """Forecast every series in one batch; keep those whose median path reaches the limit within the horizon."""
    ready = [(s, prepare(s.values)) for s in series if s.limit and s.limit > 0]
    ready = [(s, c) for s, c in ready if c is not None]
    if not ready:
        return []
    q = Toto.predict(np.stack([c for _, c in ready]))
    out: list[Heading] = []
    for (s, ctx), qs in zip(ready, q):
        i50 = first_crossing(qs[:, Q50], s.limit)
        if i50 is None:
            continue
        i90 = first_crossing(qs[:, Q90], s.limit)
        i10 = first_crossing(qs[:, Q10], s.limit)
        step = s.step_seconds

        def when(i: int | None) -> float | None:
            return None if i is None else s.end + (i + 1) * step

        known = [v for v in s.values if v is not None]
        out.append(Heading(
            kind=s.kind, namespace=s.namespace, name=s.name, container=s.container, limit=round(s.limit, 1),
            unit=s.unit, now=round(known[-1], 1), peak=round(max(known), 1), at=when(i50),
            earliest=when(i90 if i90 is not None else i50), latest=when(i10),
            slope_per_hour=round(theil_sen(s.values, step), 3), since=s.detail.get("since", ""),
            history=[round(v, 1) if v is not None else None for v in s.values[-24:]]))
    out.sort(key=lambda h: h.at)
    return out


def rise_since(values: list[float | None], times: list[float], change_at: float, step_seconds: float) -> bool:
    """Did the rise begin with a change (a rollout)? Flat or falling before it, clearly rising after it."""
    before = [v for v, t in zip(values, times) if t < change_at]
    after = [v for v, t in zip(values, times) if t >= change_at]
    if len(before) < 12 or len(after) < 12:
        return False
    s_before, s_after = theil_sen(before, step_seconds), theil_sen(after, step_seconds)
    return s_after > 0 and s_after > 2 * max(s_before, 0.0)
