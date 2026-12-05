"""Approval pauses and crash recovery on the shared Postgres checkpoint store.

    docker run -d --rm --name sniffdog-pg -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=ckpt -p 55432:5432 postgres:16-alpine
    SNIFFDOG_TEST_PG_URL=postgresql://postgres:pw@127.0.0.1:55432/ckpt pytest tests/integration -q

Skipped without SNIFFDOG_TEST_PG_URL. Note: psycopg's async mode cannot run on Windows'
default ProactorEventLoop; the process must use the selector loop (set below for the test;
for uvicorn on Windows start it with --loop asyncio and a selector policy).
"""

import asyncio
import os
import sys

import pytest

URL = os.getenv("SNIFFDOG_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not URL, reason="SNIFFDOG_TEST_PG_URL not set")

from backend.harness import FixHarness, FixMemory, HarnessError, Outcome  # noqa: E402

from ..harness_helpers import ENTITY, FakeClock, RealishExecutor, ScriptedMetrics, contract, prediction  # noqa: E402


@pytest.fixture(autouse=True)
def selector_loop_on_windows():
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    yield
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())


def test_pending_approval_survives_restart_on_postgres(tmp_path):
    mem = FixMemory(tmp_path / "mem.sqlite3")
    clock = FakeClock()
    exe = RealishExecutor()
    metrics = ScriptedMetrics(clock)
    metrics.set(ENTITY, "memory_usage", lambda m: 90.0 if m.applied_at is None else 50.0)
    exe._on_apply = lambda a: setattr(metrics, "applied_at", clock.t)

    def process():
        return FixHarness(mem, [], metrics, exe, poll_interval=5.0, clock=clock.now, sleep=clock.sleep,
                          checkpoint_path=URL)

    mem.record_incident(prediction(pid="pg1"))
    cid = "fc_pg_" + os.urandom(3).hex()  # the shared DB outlives a single test run
    mem.add_proposed(contract(incident="pg1", cid=cid))

    async def scenario():
        first = process()
        report = await first.execute(cid)
        assert report.status == "awaiting_approval"
        await first.aclose()

        second = process()  # a different process on the same database
        try:
            assert await second.pending_decision(cid) is not None
            with pytest.raises(HarnessError):
                await second.decide(cid)  # needs a decision
            return await second.decide(cid, approved_by="alice")
        finally:
            await second.aclose()

    assert asyncio.run(scenario()).outcome is Outcome.CONFIRMED
