"""The same fix memory, workspace, receipt ledger and canary run on SQLite and on real Postgres.

Postgres here is PGlite (PostgreSQL 17 compiled to WASM, served over the wire protocol by Node), so
no Docker is needed. Skipped when Node or py-pglite is unavailable. PGlite serves one connection,
so cross-server races are covered by design (transactions, advisory lock), not exercised here.
"""

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from backend.harness import FixHarness, FixMemory, Outcome
from backend.harness.collab import Workspace
from backend.harness.contract import Evidence

from .harness_helpers import contract, prediction

PORT = 54329


@pytest.fixture()
def pg_url():
    """A fresh, empty PGlite (real PostgreSQL 17) per test: starts in about a second."""
    pytest.importorskip("py_pglite")
    if not shutil.which("node"):
        pytest.skip("Node.js is needed for PGlite")
    from py_pglite import PGliteConfig, PGliteManager

    work = Path(os.getenv("SNIFFDOG_PGLITE_WORKDIR", Path.home() / ".sniffdog" / "pglite"))
    work.mkdir(parents=True, exist_ok=True)
    if not (work / "node_modules" / "@electric-sql" / "pglite-socket").exists():
        (work / "package.json").write_text(json.dumps({"name": "sniffdog-pglite", "private": True, "dependencies": {
            "@electric-sql/pglite": "^0.3.0", "@electric-sql/pglite-socket": "^0.0.8"}}), encoding="utf-8")
        # py-pglite's own installer calls `npm` without a shell, which fails on Windows (npm.cmd)
        subprocess.run("npm install --no-audit --no-fund", cwd=work, shell=True, check=True, capture_output=True)
    (work / "pglite_manager.js").unlink(missing_ok=True)  # py-pglite bakes the port into it on first use
    with PGliteManager(PGliteConfig(use_tcp=True, tcp_port=PORT, work_dir=work, auto_install_deps=False,
                                    timeout=90)):
        yield f"postgresql://postgres:postgres@127.0.0.1:{PORT}/postgres?sslmode=disable"


@pytest.fixture(params=["sqlite", "postgres"])
def url(request, tmp_path):
    if request.param == "sqlite":
        return str(tmp_path / "mem.sqlite3")
    return request.getfixturevalue("pg_url")


def finished(mem, cid, outcome=Outcome.CONFIRMED, evidence=Evidence.CAUSAL, incident=None):
    c = contract(cid=cid, incident=incident or f"inc-{cid}")
    mem.record_incident(prediction(pid=c.incident_id))
    mem.add_proposed(c)
    assert mem.claim(c.id, "alice")
    mem.record_outcome(c.id, outcome, evidence, {"detail": "held", "causal": {"memory_usage": {"effect": 0.4}}})
    return c


def test_memory_semantics_are_identical(url):
    mem = FixMemory(url)
    assert mem._db.dialect == ("postgres" if url.startswith("postgresql") else "sqlite")
    c = finished(mem, "fc_pg1")
    assert not mem.claim(c.id, "bob")  # exactly one claim ever wins
    att = mem.get_attempt(c.id)
    assert att.outcome is Outcome.CONFIRMED and att.evidence is Evidence.CAUSAL and att.approved_by == "alice"
    assert att.detail["causal"]["memory_usage"]["effect"] == 0.4
    mem.annotate(c.id, "gitops", {"state": "open"})
    assert mem.get_attempt(c.id).detail["gitops"] == {"state": "open"} and "causal" in mem.get_attempt(c.id).detail

    # timestamps keep sub-second precision (Postgres REAL would have rounded epoch seconds away)
    assert abs(mem.get_attempt(c.id).finished_at - __import__("time").time()) < 60

    # re-proposing an id starts it over
    mem.add_proposed(contract(cid="fc_pg1", incident="inc-fc_pg1"))
    assert mem.get_attempt("fc_pg1").status == "proposed" and mem.get_attempt("fc_pg1").outcome is None

    # memory statistics and recall work the same
    for i in range(3):
        finished(mem, f"fc_hist{i}")
    stats = mem.class_stats("oom:patch_memory_limit")
    assert stats.trials == 3 and stats.successes == 3
    sig, _ = mem.record_incident(prediction(pid="inc-new"))
    assert sig.failure_type == "oom" and mem.record_incident(prediction(pid="inc-new"))[1] == []  # idempotent
    assert [r.fix_class for r in mem.recall(sig)] == ["oom:patch_memory_limit"]
    assert [a.contract.id for a in mem.list_attempts(statuses=["finished"], limit=2)][0].startswith("fc_hist")
    assert {i["id"] for i in mem.list_incidents()} >= {"inc-new", "inc-fc_hist0"}
    mem.close()


def test_workspace_and_receipt_ledger_are_identical(url):
    mem = FixMemory(url)
    ws = Workspace(mem)
    token = ws.add_user("priya", namespaces=["default"])
    alice = ws.ensure_user("alice")
    assert ws.user_for_token(token).handle == "priya"
    for i in range(3):
        finished(mem, f"fc_l{i}")
        ws.issue_receipt(f"fc_l{i}")
    assert ws.issue_receipt("fc_l1")["integrity"]["seq"] == 2  # idempotent
    assert ws.verify_ledger()["ok"] and ws.verify_ledger()["receipts"] == 3

    ws.share(alice, "fc_l0", "@priya", "token=supersecret123 same leak")
    ws.comment(alice, "fc_l0", "@priya please check")
    ws.assign(alice, "fc_l0", "priya")
    ws.assign(alice, "fc_l0", "priya")  # ON CONFLICT DO NOTHING
    ws.watch(ws.user("priya"), "default/*")
    ws.watch(ws.user("priya"), "default/*")
    inbox = ws.inbox(ws.user("priya"))
    assert sorted(i["kind"] for i in inbox) == ["assigned", "mention", "share"]  # one each: re-assigning is not news
    assert "supersecret123" not in inbox[-1]["note"]
    assert ws.mark_read(ws.user("priya")) == 3
    assert ws.fix(alice, "fc_l0")["assignees"] == ["priya"]

    body = json.loads(mem._db.execute("SELECT body FROM receipts WHERE seq=2").fetchone()["body"])
    body["proof"]["outcome"] = "refuted"
    mem._db.execute("UPDATE receipts SET body=? WHERE seq=2", (json.dumps(body),))
    assert not ws.verify_ledger()["ok"]  # tampering is caught on either engine
    mem.close()


def test_a_causal_canary_runs_with_its_memory_on_postgres(url):
    from .test_causal_canary import FAST, ArmWorld, add
    from .harness_helpers import FakeClock, RealishExecutor

    clock = FakeClock()
    world = ArmWorld(clock, "real_fix")
    ex = RealishExecutor(on_apply=lambda a: setattr(world, "promoted_at", world.promoted_at or clock.t))
    mem = FixMemory(url)
    ws = Workspace(mem)
    h = FixHarness(mem, [], world, ex, poll_interval=5.0, clock=clock.now, sleep=clock.sleep, causal=FAST)
    h.subscribe(ws.on_harness_event)
    c = add(mem, contract(cid="fc_pgcanary", within=300, sustain=20))
    report = asyncio.run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED and report.evidence is Evidence.CAUSAL
    assert ws.receipt(ws.ensure_user("alice"), c.id)["integrity"]["seq"] == 1
    mem.close()


def test_one_database_url_configures_every_store(monkeypatch):
    from backend.harness.db import database_url

    monkeypatch.delenv("SNIFFDOG_MEMORY_DB", raising=False)
    monkeypatch.delenv("SNIFFDOG_CHECKPOINT_DB", raising=False)
    monkeypatch.delenv("SNIFFDOG_DATABASE_URL", raising=False)
    assert database_url("SNIFFDOG_MEMORY_DB", "runs/fix_memory.sqlite3") == "runs/fix_memory.sqlite3"
    monkeypatch.setenv("SNIFFDOG_DATABASE_URL", "postgresql+psycopg://sd:pw@db:5432/sniffdog")
    assert database_url("SNIFFDOG_MEMORY_DB", "x") == "postgresql://sd:pw@db:5432/sniffdog"
    assert database_url("SNIFFDOG_CHECKPOINT_DB", "x") == "postgresql://sd:pw@db:5432/sniffdog"
    monkeypatch.setenv("SNIFFDOG_MEMORY_DB", "local.sqlite3")  # a store-specific setting still wins
    assert database_url("SNIFFDOG_MEMORY_DB", "x") == "local.sqlite3"
