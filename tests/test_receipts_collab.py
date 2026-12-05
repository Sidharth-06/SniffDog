"""Fix receipts (redaction, tamper evidence, rendering) and the team workspace (tracker, inbox, sharing)."""

import asyncio
import json

import pytest

from backend.harness import Action, ActionKind, FixMemory, Outcome
from backend.harness import receipts as rc
from backend.harness.collab import Forbidden, NotFound, Workspace
from backend.harness.contract import Evidence
from backend.harness.redaction import MARK, redact, redact_text

from .harness_helpers import contract, prediction


def run(coro):
    return asyncio.run(coro)


# ── redaction ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("secret", [
    "password=hunter2", "API_KEY: abcdef123456", "Authorization: Bearer abc.def.ghijklmnop",
    "postgres://app:s3cr3t@db.prod:5432/orders", "AKIAIOSFODNN7EXAMPLE",
    "ghp_" + "a" * 36, "xoxb-1234567890-abcdefghij", "sk-ant-" + "b" * 30, "KGAT_" + "c" * 32,
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
])
def test_secrets_are_redacted(secret):
    text, n = redact_text(f"log line: {secret} end")
    assert n >= 1 and MARK in text
    leaked = [part for part in ("hunter2", "abcdef123456", "s3cr3t", "AKIAIOSFODNN7EXAMPLE", "a" * 36,
                                "abcdefghij", "b" * 30, "c" * 32, "SflKxwRJSM", "MIIEow") if part in secret]
    assert not any(p in text for p in leaked)


def test_ordinary_text_survives_and_structures_are_walked():
    data = {"msg": "GET /healthz 200 in 3ms", "n": 4, "list": ["token=zzz999zzz", "ok"]}
    out, n = redact(data)
    assert out["msg"] == data["msg"] and out["n"] == 4 and n == 1 and out["list"][0] == f"token={MARK}"


# ── receipts ─────────────────────────────────────────────────────────────────

def finished(mem: FixMemory, cid: str, *, namespace="default", outcome=Outcome.CONFIRMED, evidence=Evidence.CAUSAL,
             approved_by="alice", explanation="memory climbing; DB_PASSWORD=hunter2 in env dump"):
    c = contract(cid=cid, incident=f"inc-{cid}", within=300)
    c.actions = [Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="checkout-api", namespace=namespace,
                        params={"increase_pct": 25})]
    p = prediction(pid=c.incident_id)
    p["explanation"] = explanation
    mem.record_incident(p)
    mem.add_proposed(c)
    mem.claim(c.id, approved_by)
    mem.record_outcome(c.id, outcome, evidence, {
        "detail": "causal canary: causally confirmed: memory_usage: benefit +40.0% vs control; promoted, then held",
        "causal": {"memory_usage": {"decision": "confirmed", "batches": 4, "effect": 0.4, "lower": 0.38,
                                    "upper": 0.42, "treatment_level": 55.0, "control_level": 92.0, "reason": ""},
                   "_mechanical": ["memory_usage"]},
        "timeline": [{"t": t, "treatment": {"memory_usage": 55.0}, "control": {"memory_usage": 92.0}}
                     for t in range(0, 100, 5)],
        "rollbacks": ["deleted canary arm checkout-api-sdtx", "deleted canary arm checkout-api-sdbx"],
    }, approved_by=approved_by)
    return c


def test_receipt_tells_the_story_and_carries_the_proof_redacted():
    mem = FixMemory()
    ws = Workspace(mem)
    finished(mem, "fc_r1")
    r = ws.issue_receipt("fc_r1")
    assert r["status"] == "confirmed" and r["proof"]["evidence"] == "causal" and r["changes"]["promoted"]
    assert r["proof"]["causal"]["memory_usage"]["effect"] == 0.4
    assert r["proof"]["caveats"] and "hunter2" not in json.dumps(r) and r["redactions"] >= 1
    assert r["memory"]["trials"] == 1 and r["memory"]["held"] == 1
    md = rc.render_markdown(r)
    assert "benefit +40.0% vs control" in md and "receipt #1" in md and "Promoted to the workload" in md
    page = rc.render_html(r)
    assert "<svg" in page and "treatment" in page
    assert rc.verify(rc.extract(page)) == []  # the shared HTML file verifies on its own


def test_editing_a_receipt_or_using_the_wrong_key_is_detected():
    mem = FixMemory()
    ws = Workspace(mem)
    finished(mem, "fc_r2")
    r = ws.issue_receipt("fc_r2")
    forged = json.loads(json.dumps(r))
    forged["decision"]["approved_by"] = "mallory"
    assert any("content hash mismatch" in p for p in rc.verify(forged))
    signed = rc.seal({k: v for k, v in r.items() if k != "integrity"}, seq=1, prev_chain=rc.GENESIS, key="k1")
    assert rc.verify(signed, key="k1") == []
    assert any("signature mismatch" in p for p in rc.verify(signed, key="k2"))
    assert rc.verify(ws.receipt(ws.ensure_user("alice"), "fc_r2")) == []
    assert rc.verify({**r, "integrity": None}) == ["no integrity block: this is a draft, not an issued receipt"]


def test_the_ledger_detects_edits_and_deletions_anywhere_in_history():
    mem = FixMemory()
    ws = Workspace(mem)
    for i in range(3):
        finished(mem, f"fc_l{i}")
        ws.issue_receipt(f"fc_l{i}")
    assert ws.issue_receipt("fc_l1")["integrity"]["seq"] == 2  # idempotent: re-issuing changes nothing
    ok = ws.verify_ledger()
    assert ok["ok"] and ok["receipts"] == 3
    body = json.loads(mem._db.execute("SELECT body FROM receipts WHERE seq=2").fetchone()["body"])
    body["proof"]["outcome"] = "refuted"
    mem._db.execute("UPDATE receipts SET body=? WHERE seq=2", (json.dumps(body),))
    assert not ws.verify_ledger()["ok"]
    mem._db.execute("UPDATE receipts SET body=? WHERE seq=2", (json.dumps({**body, "proof": {
        **body["proof"], "outcome": "confirmed"}}),))
    assert ws.verify_ledger()["ok"]
    mem._db.execute("DELETE FROM receipts WHERE seq=2")
    report = ws.verify_ledger()
    assert not report["ok"] and any("gap or reorder" in p or "does not follow" in p for p in report["problems"])


def test_unfinished_fixes_get_drafts_not_receipts():
    mem = FixMemory()
    ws = Workspace(mem)
    c = contract(cid="fc_draft")
    mem.record_incident(prediction(pid=c.incident_id))
    mem.add_proposed(c)
    with pytest.raises(ValueError):
        ws.issue_receipt("fc_draft")
    draft = ws.receipt(ws.ensure_user("alice"), "fc_draft")
    assert draft["status"] == "proposed" and "integrity" not in draft
    assert "draft" in rc.render_markdown(draft)


# ── the workspace ────────────────────────────────────────────────────────────

def team():
    mem = FixMemory()
    ws = Workspace(mem)
    tokens = {
        "alice": ws.add_user("alice", "Alice", admin=True),
        "priya": ws.add_user("priya", "Priya", namespaces=["default"]),
        "rahul": ws.add_user("rahul", "Rahul", namespaces=["payments"]),
    }
    return mem, ws, tokens


def test_tokens_identify_users_and_are_only_stored_hashed():
    mem, ws, tokens = team()
    assert ws.user_for_token(tokens["priya"]).handle == "priya"
    assert ws.user_for_token("sdg_wrong") is None
    stored = [r["token_sha256"] for r in mem._db.execute("SELECT token_sha256 FROM users")]
    assert tokens["priya"] not in stored and rc.sha256(tokens["priya"].encode()) in stored
    with pytest.raises(ValueError):
        ws.add_user("Bad Handle!")


def test_namespaces_limit_what_people_see_and_receive():
    mem, ws, _ = team()
    finished(mem, "fc_shop", namespace="default")
    finished(mem, "fc_pay", namespace="payments")
    alice, priya, rahul = ws.user("alice"), ws.user("priya"), ws.user("rahul")
    assert {f["id"] for f in ws.fixes(alice)} == {"fc_shop", "fc_pay"}
    assert [f["id"] for f in ws.fixes(priya)] == ["fc_shop"]
    with pytest.raises(NotFound):
        ws.fix(priya, "fc_pay")  # indistinguishable from a missing fix
    with pytest.raises(Forbidden):
        ws.share(alice, "fc_pay", "priya")  # cannot hand someone a fix they may not see
    with pytest.raises(NotFound):
        ws.share(alice, "fc_shop", "nobody")
    ws.share(alice, "fc_shop", "@priya", "same leak hit payments last week")
    assert [i["contract_id"] for i in ws.inbox(rahul)] == []


def test_share_inbox_comments_mentions_assignment_and_tracker_filters():
    mem, ws, _ = team()
    finished(mem, "fc_a", approved_by="alice")
    alice, priya = ws.user("alice"), ws.user("priya")
    ws.share(alice, "fc_a", "priya", "same leak; token=abc123secret")
    (item,) = ws.inbox(priya, unread_only=True)
    assert item["kind"] == "share" and item["sender"] == "alice" and "abc123secret" not in item["note"]
    assert item["fix"]["status"] == "confirmed"
    ws.mark_read(priya)
    assert ws.inbox(priya, unread_only=True) == []

    ws.comment(alice, "fc_a", "@priya can you check the heap dump? cc @nobody")
    mention = ws.inbox(priya, unread_only=True)
    assert [m["kind"] for m in mention] == ["mention"]
    ws.assign(alice, "fc_a", "priya")
    assert ws.inbox(priya, unread_only=True)[0]["kind"] == "assigned"

    detail = ws.fix(priya, "fc_a")
    assert detail["assignees"] == ["priya"] and len(detail["comments"]) == 1 and detail["shares"][0]["sender"] == "alice"
    assert [f["id"] for f in ws.fixes(alice, by="priya")] == ["fc_a"]  # assignee counts as "by"
    assert [f["id"] for f in ws.fixes(alice, status="confirmed", service="default/*")] == ["fc_a"]
    assert ws.fixes(alice, status="running") == [] and ws.fixes(alice, service="payments/*") == []


def test_watchers_hear_about_verdicts_and_receipts_are_issued_from_harness_events():
    """End to end: a causal canary reaches a verdict; the workspace seals its receipt and tells watchers."""
    from .test_causal_canary import add, rig

    h, ex, mem, _ = rig("real_fix")
    ws = Workspace(mem)
    h.subscribe(ws.on_harness_event)
    priya = ws.ensure_user("priya")
    ws.watch(priya, "default/checkout-api")
    c = add(mem, contract(cid="fc_e2e", within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED
    (note,) = ws.inbox(priya)
    assert note["kind"] == "verdict" and note["contract_id"] == "fc_e2e"
    r = ws.receipt(priya, "fc_e2e")
    assert r["integrity"]["seq"] == 1 and r["proof"]["evidence"] == "causal"
    assert r["proof"]["causal"]["memory_usage"]["lower"] > 0
    assert ws.verify_ledger()["ok"]


# ── token lifecycle ──────────────────────────────────────────────────────────

def test_tokens_expire_rotate_and_can_be_revoked(monkeypatch):
    now = [1_000_000.0]
    ws = Workspace(FixMemory(), clock=lambda: now[0])
    monkeypatch.setenv("SNIFFDOG_TOKEN_TTL_DAYS", "30")
    old = ws.add_user("ana", "Ana")
    assert ws.user_for_token(old).handle == "ana"
    assert ws.user("ana").token_expires_at == pytest.approx(now[0] + 30 * 86400)

    now[0] += 29 * 86400
    assert ws.user_for_token(old) is not None  # still inside the window
    now[0] += 2 * 86400
    assert ws.user_for_token(old) is None  # expired

    fresh = ws.rotate_token("ana")
    assert ws.user_for_token(fresh).handle == "ana" and ws.user_for_token(old) is None  # old stays dead
    ws.revoke_token("ana")
    assert ws.user_for_token(fresh) is None
    with pytest.raises(NotFound):
        ws.rotate_token("nobody")


def test_ttl_zero_means_the_token_never_expires(monkeypatch):
    now = [1_000_000.0]
    ws = Workspace(FixMemory(), clock=lambda: now[0])
    monkeypatch.setenv("SNIFFDOG_TOKEN_TTL_DAYS", "0")
    tok = ws.add_user("bo")
    now[0] += 10 * 365 * 86400
    assert ws.user_for_token(tok).handle == "bo" and ws.user("bo").token_expires_at is None
