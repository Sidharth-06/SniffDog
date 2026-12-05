"""Read access to live telemetry for the verdict loop."""

from __future__ import annotations

from datetime import datetime
from typing import Callable, Protocol


class MetricSource(Protocol):
    async def read(self, entity_id: str, metric: str) -> float | None:
        """Current value, or None when there is no fresh data."""


class StoreMetricSource:
    """Adapts ``TimeSeriesStore``. Stale data counts as *no data*, never as a stable value."""

    def __init__(
        self,
        store,
        *,
        smooth: int = 3,
        max_age_seconds: float = 60.0,
        now: Callable[[], datetime] = datetime.utcnow,
    ) -> None:
        self._store = store
        self._smooth = max(1, smooth)
        self._max_age = max_age_seconds
        self._now = now

    def list_metrics(self, entity_id: str) -> list[str]:
        return [m for m in self._store.get_entity_metrics(entity_id) if self._store.has_metric(entity_id, m)]

    async def read(self, entity_id: str, metric: str) -> float | None:
        if not self._store.has_metric(entity_id, metric):
            return None
        series = self._store.get_series(entity_id, metric)
        if not series:
            return None
        ts, _ = series[-1]
        if (self._now() - ts).total_seconds() > self._max_age:
            return None
        tail = [v for _, v in series[-self._smooth:]]
        return sum(tail) / len(tail)
