"""`sniffdog doctor`: one command that says what is connected, what is not, and the one thing to do about it."""

import json

import pytest
from typer.testing import CliRunner

from sniffdog import doctor, llm

from .test_kube_connect import PROXY, STACK, cluster, vector  # noqa: F401  (cluster is a fixture)

runner = CliRunner()
SSAR = "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews"
DATA = {PROXY: lambda q: (200, vector(12))}


@pytest.fixture()
def home(tmp_path, monkeypatch):
    import sniffdog.backends as b

    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setattr(b, "CREDENTIALS", tmp_path / "home" / "credentials.json")
    monkeypatch.setattr(llm, "HOME", tmp_path / "home")
    monkeypatch.setattr(llm, "_system_keyring", lambda: None)  # never read the developer's real keychain
    for name in ("SNIFFDOG_AGENT_MODEL", "SNIFFDOG_SERVER_URL", "SNIFFDOG_TOKEN", "SNIFFDOG_GITOPS_CONFIG",
                 "SNIFFDOG_HARNESS_EXECUTOR",  # another test's demo mode must not decide what is checked here
                 *(p.env for p in llm.PROVIDERS.values())):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(*args):
    from sniffdog.cli import app

    result = runner.invoke(app, ["doctor", *args])
    if "--json" not in args:  # the console wraps at 80 columns; the tests read sentences, not line breaks
        result.text = " ".join(result.output.split())
    return result


def test_a_new_machine_gets_a_short_list_of_what_to_do(home, monkeypatch):
    monkeypatch.setenv("KUBECONFIG", str(home / "missing"))
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    r = run()
    assert r.exit_code == 1, r.text
    assert "✗ model" in r.text and "sniffdog setup" in r.text
    assert "✗ cluster" in r.text and "No kubeconfig found" in r.text and "kubectl" in r.text
    assert "Traceback" not in r.text and "ConfigException" not in r.text
    assert "2 things to fix" in r.text
    # nothing can be said about metrics or permissions without a cluster, so they are not listed as failures
    assert "✗ metrics" not in r.text and "✗ access" not in r.text


def test_everything_connected_reads_as_ready(home, cluster, monkeypatch):  # noqa: F811
    cluster({"/api/v1/services": (200, {"items": STACK}), **DATA},
            posts={SSAR: (201, {"status": {"allowed": True}})})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setattr(llm, "check_key", lambda provider, key, model=None: llm.KeyCheck(True, "ok", "answered", 9))
    r = run()
    assert r.exit_code == 0, r.text
    assert "✓ model" in r.text and "anthropic:claude-haiku-5-5" in r.text
    assert "✓ cluster" in r.text and "staging" in r.text and "v1.31.2" in r.text
    assert "✓ access" in r.text
    assert "✓ metrics" in r.text and "found in the cluster" in r.text
    assert "Ready" in r.text and "✗" not in r.text


def test_a_key_that_stopped_working_is_reported_with_the_providers_reason(home, cluster, monkeypatch):  # noqa: F811
    cluster({"/api/v1/services": (200, {"items": STACK}), **DATA})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setattr(llm, "check_key", lambda provider, key, model=None: llm.KeyCheck(
        False, "no_credit", "HTTP 402", advice="The account has no credit for API calls."))
    r = run()
    assert r.exit_code == 1 and "✗ model" in r.text and "no credit" in r.text


def test_a_cluster_without_prometheus_says_what_that_costs_and_what_to_do(home, cluster, monkeypatch):  # noqa: F811
    cluster({"/api/v1/services": (200, {"items": []})})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setattr(llm, "check_key", lambda provider, key, model=None: llm.KeyCheck(True, "ok", "answered", 9))
    r = run()
    assert r.exit_code == 1
    assert "✗ metrics" in r.text and "No Prometheus" in r.text and "SNIFFDOG_PROMETHEUS_URL" in r.text


def test_the_same_report_as_json_for_scripts(home, monkeypatch):
    monkeypatch.setenv("KUBECONFIG", str(home / "missing"))
    r = run("--json")
    checks = {c["name"]: c for c in json.loads(r.output)}
    assert checks["cluster"]["ok"] is False and "kubeconfig" in checks["cluster"]["detail"].lower()
    assert checks["model"]["ok"] is False and r.exit_code == 1


def test_the_agent_is_briefed_on_a_missing_cluster_in_words_it_can_act_on(home, monkeypatch):
    monkeypatch.setenv("KUBECONFIG", str(home / "missing"))
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    checks = doctor.preflight()
    assert [c.name for c in checks] == ["cluster", "metrics"] and checks[0].ok is False
    brief = doctor.environment_text(checks)
    assert "cluster: NOT CONNECTED" in brief and "No kubeconfig found" in brief
    assert "do not call" in brief.lower()


def test_the_agent_is_briefed_on_what_is_connected(home, cluster):  # noqa: F811
    cluster({"/api/v1/services": (200, {"items": STACK}), **DATA})
    brief = doctor.environment_text(doctor.preflight())
    assert "cluster: connected" in brief and "staging" in brief
    assert "metrics: Prometheus" in brief and "found in the cluster" in brief


def test_for_the_claude_code_plugin_no_model_key_is_asked_for(home, cluster, monkeypatch):  # noqa: F811
    """With the plugin, Claude does the investigating: a missing model key is not something to fix."""
    cluster({"/api/v1/services": (200, {"items": STACK}), **DATA},
            posts={SSAR: (201, {"status": {"allowed": True}})})
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/bin/{name}")  # sniffdog-guard is installed
    r = run("--plugin")
    assert r.exit_code == 0, r.output
    text = r.text.replace("sniffdog setup --slack", "")  # Slack is optional and has its own setup
    assert "✗" not in text and "sniffdog setup" not in text
    assert "✓ guard" in r.text and "✓ cluster" in r.text and "✓ metrics" in r.text


def test_for_the_plugin_a_missing_guard_is_the_thing_to_fix(home, cluster, monkeypatch):  # noqa: F811
    cluster({"/api/v1/services": (200, {"items": STACK}), **DATA})
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    monkeypatch.setattr(doctor, "_beside_sniffdog", lambda name: False)
    r = run("--plugin")
    assert r.exit_code == 1 and "✗ guard" in r.text and "reinstall" in r.text.lower()


def test_in_demo_mode_the_agent_is_not_told_the_cluster_is_missing(home, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_HARNESS_EXECUTOR", "simulated")
    checks = doctor.preflight()
    assert [c.name for c in checks] == ["cluster"] and checks[0].ok is None and "demo" in checks[0].detail
    assert "NOT CONNECTED" not in doctor.environment_text(checks)
