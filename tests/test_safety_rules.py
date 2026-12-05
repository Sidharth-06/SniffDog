"""The rules that keep Sniffdog's public promises true: a person approves, registration is optional and
deletable, only request-serving workloads are copied, and a test that died is cleaned up by the next command."""

import pytest
from typer.testing import CliRunner

from backend.harness import FixMemory
from sniffdog import telemetry

from .harness_helpers import contract, prediction
from .test_cli import env  # noqa: F401 - fixture
from .test_telemetry import endpoint  # noqa: F401 - fixture

runner = CliRunner()


def cli(*args):
    from sniffdog.cli import app

    return runner.invoke(app, list(args))


# ── approving is a person's decision ─────────────────────────────────────────

def test_approving_a_fix_without_a_terminal_is_refused(env):  # noqa: F811
    tmp_path, monkeypatch = env
    monkeypatch.delenv("SNIFFDOG_UNATTENDED_APPROVE", raising=False)
    r = cli("review", "fc_open01", "--approve", "--yes")  # what an agent's shell would run
    assert r.exit_code == 1 and "needs a person at a terminal" in r.output
    mem = FixMemory(tmp_path / "mem.sqlite3")
    assert mem.get_attempt("fc_open01").status == "proposed"  # nothing started
    mem.close()


@pytest.mark.parametrize("command", ["approve", "promote"])
def test_referee_approval_without_a_terminal_is_refused(env, command):  # noqa: F811
    _, monkeypatch = env
    monkeypatch.delenv("SNIFFDOG_UNATTENDED_APPROVE", raising=False)
    r = cli("referee", command, "sub_123")
    assert r.exit_code == 1 and "needs a person at a terminal" in r.output


def test_rejecting_needs_no_terminal(env):  # noqa: F811
    _, monkeypatch = env
    monkeypatch.delenv("SNIFFDOG_UNATTENDED_APPROVE", raising=False)
    r = cli("review", "fc_open01", "--reject", "--reason", "not now")
    assert r.exit_code == 0, r.output


# ── registration is optional, and can be deleted ─────────────────────────────

def test_enter_skips_registration_and_it_is_not_offered_again(endpoint, monkeypatch):  # noqa: F811
    import sniffdog.cli as c

    asked = []
    monkeypatch.setattr(c, "_can_prompt", lambda: True)
    monkeypatch.setattr(c.typer, "prompt", lambda *a, **k: asked.append(a) or "")
    c._register_first_run()
    assert len(asked) == 1 and telemetry.declined() and not telemetry.identity().get("email")
    c._register_first_run()
    assert len(asked) == 1  # skipped once: never asked again
    telemetry.flush()
    assert not [path for path, _ in endpoint(0) if path == "/v1/register"]


def test_no_email_is_asked_of_someone_who_turned_statistics_off(endpoint, monkeypatch):  # noqa: F811
    import sniffdog.cli as c

    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "off")
    monkeypatch.setattr(c, "_can_prompt", lambda: True)
    monkeypatch.setattr(c.typer, "prompt", lambda *a, **k: pytest.fail("asked for an email"))
    c._register_first_run()
    assert not telemetry.declined()  # not asked, so not recorded as an answer either


def test_registering_later_clears_the_skip(endpoint):  # noqa: F811
    telemetry.decline()
    telemetry.register("priya@example.com")
    assert telemetry.registered() and not telemetry.declined()


def test_unregister_deletes_the_server_copy_and_starts_a_new_install_id(endpoint):  # noqa: F811
    telemetry.register("priya@example.com", "Priya")
    old = telemetry.identity()["install_id"]
    endpoint(1)
    assert telemetry.unregister() is True
    sent = endpoint(2)
    assert ("/v1/forget", {"install_id": old}) in sent
    now = telemetry.identity()
    assert "email" not in now and "name" not in now and now["install_id"] != old
    assert telemetry.declined()  # they are not asked to register again


def test_unregister_offline_keeps_the_id_so_it_can_be_retried(endpoint, monkeypatch):  # noqa: F811
    telemetry.register("priya@example.com")
    old = telemetry.identity()["install_id"]
    monkeypatch.setenv("SNIFFDOG_TELEMETRY_URL", "http://127.0.0.1:9")  # nothing listens here
    assert telemetry.unregister() is False
    now = telemetry.identity()
    assert "email" not in now and now["install_id"] == old


# ── only a workload that answers requests is copied ──────────────────────────

def _dep(name="checkout", command=None, annotations=None, labels=None):
    return {"metadata": {"name": name, "annotations": annotations or {}},
            "spec": {"replicas": 2, "template": {
                "metadata": {"labels": {"app": name, **(labels or {})}},
                "spec": {"containers": [{"name": "app", "command": command or []}]}}}}


def _svc(name="checkout", ports=({"name": "http", "port": 80},), cluster_ip="10.0.0.7"):
    return {"spec": {"selector": {"app": name}, "clusterIP": cluster_ip, "ports": list(ports)}}


def test_a_web_service_is_copied():
    from backend.harness.causal import clone_blockers

    assert clone_blockers(_dep(), [_svc()]) == []
    assert clone_blockers(_dep(command=["server", "--batch-size", "8", "--queue-depth=4"]), [_svc()]) == []


@pytest.mark.parametrize("deployment, service, says", [
    (_dep("emailer"), _svc("emailer", ports=[{"name": "metrics", "port": 9090}]), "metrics/health"),
    (_dep("emailer"), _svc("emailer", cluster_ip="None"), "headless"),
    (_dep("billing-worker"), _svc("billing-worker"), "'worker'"),
    (_dep("api", command=["celery", "-A", "app", "worker"]), _svc("api"), "'celery'"),
    (_dep("api", labels={"app.kubernetes.io/component": "consumer"}), _svc("api"), "'consumer'"),
])
def test_a_workload_that_looks_like_a_worker_is_not_copied(deployment, service, says):
    from backend.harness.causal import clone_blockers

    (why,) = clone_blockers(deployment, [service])
    assert says in why and "clone-safe=true" in why


def test_the_owner_can_vouch_for_or_forbid_a_copy(monkeypatch):
    from backend.harness.causal import CLONE_SAFE_KEY, clone_blockers

    vouched = _dep("billing-worker", annotations={CLONE_SAFE_KEY: "true"})
    assert clone_blockers(vouched, [_svc("billing-worker")]) == []
    assert clone_blockers(_dep(annotations={CLONE_SAFE_KEY: "false"}), [_svc()])

    monkeypatch.setenv("SNIFFDOG_CLONE", "annotated")  # nothing is copied unless its owner said so
    (why,) = clone_blockers(_dep(), [_svc()])
    assert "SNIFFDOG_CLONE=annotated" in why
    assert clone_blockers(_dep(annotations={CLONE_SAFE_KEY: "true"}), [_svc()]) == []


def test_a_memory_limit_set_by_another_agent_is_flagged_as_moving_its_own_metric():
    from backend.harness.causal import mechanical_metrics
    from backend.harness.contract import Action, ActionKind, ContainerPatch

    c = contract(cid="fc_mech01")
    limit = Action(kind=ActionKind.PATCH_CONTAINER, target="checkout-api",
                   container_patch=ContainerPatch(container="app", resources={"limits": {"memory": "1Gi"}}))
    env_only = Action(kind=ActionKind.PATCH_CONTAINER, target="checkout-api",
                      container_patch=ContainerPatch(container="app", env={"POOL": "20"}))
    metric = c.expectations[0].metric
    assert metric == "memory_usage"
    assert mechanical_metrics(c.model_copy(update={"actions": [limit]})) == ["memory_usage"]
    assert mechanical_metrics(c.model_copy(update={"actions": [env_only]})) == []


def test_a_before_after_test_is_never_described_as_run_on_a_copy():
    from backend.harness.referee import verdict_view

    row = {"id": "sub_1", "agent": "agent:bits", "contract_id": "fc_1", "promotion": None, "reason": ""}
    direct = verdict_view({**row, "status": "running", "verification": "canary"}, None)["sentence"]
    assert "directly on the deployment" in direct and "copy" not in direct
    copied = verdict_view({**row, "status": "running", "verification": "causal"}, None)["sentence"]
    assert "live traffic" in copied and "not changed" in copied
    refuted = verdict_view({**row, "status": "refuted", "verification": "canary"}, None)["sentence"]
    assert "before and after" in refuted and "rolled back" in refuted


# ── a test that died is cleaned up by the next command ───────────────────────

@pytest.fixture()
def interrupted(env):  # noqa: F811
    """A fix memory in which fc_open01 is marked running by a process that no longer exists."""
    tmp_path, monkeypatch = env
    monkeypatch.setenv("SNIFFDOG_HARNESS_EXECUTOR", "simulated")
    mem = FixMemory(tmp_path / "mem.sqlite3")
    assert mem.claim("fc_open01", "alice")
    mem.close()
    return tmp_path, monkeypatch


def _status(tmp_path, cid="fc_open01"):
    mem = FixMemory(tmp_path / "mem.sqlite3")
    try:
        return mem.get_attempt(cid).status
    finally:
        mem.close()


def test_an_interrupted_test_is_settled(interrupted):
    import sniffdog.backends as b

    tmp_path, _ = interrupted
    (r,) = b.LocalBackend().recover_interrupted()
    assert r["contract_id"] == "fc_open01" and r["recovered"] is True and r["detail"]
    assert _status(tmp_path) != "running"
    assert b.LocalBackend().recover_interrupted() == []  # nothing left to do


def test_a_test_another_process_is_still_running_is_left_alone(interrupted):
    import sniffdog.backends as b

    tmp_path, _ = interrupted
    backend = b.LocalBackend()
    with b.test_in_flight(backend.memory_path):
        assert b.someone_is_testing(backend.memory_path)
        assert backend.recover_interrupted() == []
    assert _status(tmp_path) == "running"
    assert not b.someone_is_testing(backend.memory_path)  # the marker goes when the test ends


def test_a_marker_left_by_a_dead_process_does_not_block_cleanup(interrupted):
    import os
    import time

    import sniffdog.backends as b

    tmp_path, _ = interrupted
    backend = b.LocalBackend()
    stale = b.HOME / "running" / f"{b._marker_prefix(backend.memory_path)}-99999-0.beat"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.touch()
    old = time.time() - b.STALE_SECONDS - 5
    os.utime(stale, (old, old))
    assert not b.someone_is_testing(backend.memory_path) and not stale.exists()
    assert backend.recover_interrupted()[0]["recovered"] is True


def test_the_next_command_cleans_up_and_still_does_what_was_asked(interrupted):
    tmp_path, _ = interrupted
    r = cli("fixes")
    assert r.exit_code == 0, r.output
    assert "fc_done01" in r.output  # the command that was asked for still ran
    assert _status(tmp_path) != "running"


def test_without_a_cluster_the_interrupted_test_is_reported_not_hidden(interrupted):
    import sniffdog.backends as b

    tmp_path, monkeypatch = interrupted
    monkeypatch.setenv("SNIFFDOG_HARNESS_EXECUTOR", "none")
    (r,) = b.LocalBackend().recover_interrupted()
    assert r["recovered"] is False and "no cluster" in r["detail"]
    assert _status(tmp_path) == "running"


def test_a_git_bash_terminal_is_told_apart_from_an_ordinary_pipe():
    import io
    import sys

    from sniffdog import cli as c

    assert c._MSYS_PTY.search(r"\msys-1888ae32e00d56aa-pty0-from-master")
    assert c._MSYS_PTY.search(r"\cygwin-e022582115c10879-pty3-to-master")
    assert not c._MSYS_PTY.search(r"\msys-1888ae32e00d56aa-13244-pipe-0x4")  # a pipe between two programs
    assert c._msys_terminal(io.StringIO()) is False  # not a file handle at all: never a terminal
    assert c._msys_terminal(sys.stdin) is False  # the test runner's own input is not a terminal
