"""The finished views: the live canary timeline, the causal proof bar, and the fix/fixes screens."""

from sniffdog.ui import CanaryView, make_console, outcome_card, proof_bar

from .test_cli import cli, env  # noqa: F401  (env is a fixture)


def console():
    return make_console(record=True, width=110, force_terminal=False, color_system=None)


def test_proof_bar_separates_a_proven_benefit_from_an_unproven_one():
    proven = proof_bar(0.2, 0.6, 0.4).plain
    unproven = proof_bar(-0.4, 0.8, 0.2).plain
    assert len(proven) == len(unproven) == 41
    zero = 20
    # proven: the interval starts right of zero, so the zero marker is still visible
    assert proven[zero] == "│" and proven.index("█") > zero and "●" in proven
    # unproven: the interval covers zero, so the marker is swallowed by the interval
    assert unproven.index("█") < zero < len(unproven) - unproven[::-1].index("█")
    assert proof_bar(-0.9, -0.3, -0.5).plain.count("●") == 1


def test_canary_timeline_fills_in_and_shows_a_failure_as_one():
    c = console()
    view = CanaryView(c, title="fc_x1")
    with view.live():
        view.feed({"type": "approved", "content": "memory_limit (approved by alice)"})
        view.feed({"type": "canary_started", "content": "causal canary: leaky-sdtx vs leaky-sdbx"})
        view.feed({"type": "not_a_phase", "content": "ignored"})
        view.feed({"type": "canary_verdict", "content": "refuted: no benefit vs control"})
        view.feed({"type": "rollback", "content": "memory restored", "metadata": {"ok": True}})
    out = c.export_text()
    assert "canary fc_x1" in out
    assert "approved" in out and "canary arms created" in out and "leaky-sdtx vs leaky-sdbx" in out
    assert "✗" in out and "judged" in out and "rolled back" in out  # the refutation is marked as a failure
    assert "ignored" not in out
    assert view.finished and "waiting" not in out  # no spinner row once it is over


def test_outcome_card_colours_the_verdict_and_shows_the_detail():
    c = console()
    outcome_card(c, "fc_x1", {"outcome": "confirmed", "evidence": "causal", "detail": "benefit +40% vs control"},
                 "confirmed")
    out = c.export_text()
    assert "fc_x1" in out and "evidence: causal" in out and "benefit +40% vs control" in out


def test_fixes_prints_a_summary_line(env):  # noqa: F811
    r = cli("fixes")
    assert r.exit_code == 0, r.output
    assert "2 fixes" in r.output


def test_fix_screen_draws_the_proof_bar_for_a_causal_fix(env):  # noqa: F811
    r = cli("fix", "fc_done01")
    assert r.exit_code == 0, r.output
    assert "fc_done01" in r.output and "proof" in r.output
    assert "●" in r.output and "no effect" in r.output  # the bar and its legend
