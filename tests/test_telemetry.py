"""What Sniffdog reports to sniffdog.dev: the registration and usage counts, never cluster data, and never in the way."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from sniffdog import telemetry


@pytest.fixture()
def endpoint(tmp_path, monkeypatch):
    """A stand-in for telemetry.sniffdog.dev that records what it receives; Sniffdog's home is a temp folder."""
    import sniffdog.backends as b

    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            received.append((self.path, json.loads(body)))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setenv("SNIFFDOG_TELEMETRY_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "on")
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.setattr(telemetry, "registered", lambda: bool(telemetry.identity().get("email")))

    def wait(n, timeout=5.0):
        end = time.monotonic() + timeout
        while len(received) < n and time.monotonic() < end:
            time.sleep(0.02)
        return received

    yield wait
    server.shutdown()
    server.server_close()


def test_an_event_carries_the_install_and_short_scalars_only(endpoint, tmp_path):
    telemetry.event("verdict", outcome="proven", via="canary", details={"namespace": "shop"}, note="x" * 500)
    (path, body), = endpoint(1)
    assert path == "/v1/events"
    assert set(body) == {"install_id", "version", "os", "arch", "source", "events"}
    (event,) = body["events"]
    assert event["name"] == "verdict" and event["props"] == {"outcome": "proven", "via": "canary", "note": "x" * 64}
    assert "shop" not in json.dumps(body)  # anything that is not a short scalar is dropped before it leaves
    saved = json.loads((tmp_path / "home" / "install.json").read_text(encoding="utf-8"))
    assert saved["install_id"] == body["install_id"]  # one stable id per install


def test_usage_statistics_stop_when_turned_off(endpoint, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "off")
    telemetry.event("session", provider="anthropic")
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "on")
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    telemetry.event("session", provider="anthropic")
    time.sleep(0.3)
    assert endpoint(0) == []


def test_registration_is_saved_locally_and_sent_once(endpoint, tmp_path):
    with pytest.raises(ValueError):
        telemetry.register("not an email")
    telemetry.register("Priya@Example.com", "Priya", "Acme")
    (path, body), = endpoint(1)
    assert path == "/v1/register" and body["email"] == "priya@example.com" and body["company"] == "Acme"
    assert telemetry.registered() is True
    assert json.loads((tmp_path / "home" / "install.json").read_text(encoding="utf-8"))["email"] == "priya@example.com"


def test_an_unreachable_endpoint_never_slows_a_command(tmp_path, monkeypatch):
    import sniffdog.backends as b

    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "on")
    monkeypatch.setenv("SNIFFDOG_TELEMETRY_URL", "http://10.255.255.1")  # nothing answers here
    t = time.monotonic()
    for _ in range(20):
        telemetry.event("session", provider="anthropic")
    assert time.monotonic() - t < 0.5
    t = time.monotonic()
    telemetry.flush(timeout=0.5)
    assert time.monotonic() - t < 1.0


def test_the_first_run_asks_for_an_email_and_then_continues(endpoint, tmp_path, monkeypatch):
    import sniffdog.cli as cli
    from sniffdog import llm

    monkeypatch.setattr(cli, "_can_prompt", lambda: True)
    monkeypatch.setattr(llm, "HOME", tmp_path / "home")
    monkeypatch.setattr(llm, "_system_keyring", lambda: None)
    for name in ("SNIFFDOG_AGENT_MODEL", *(p.env for p in llm.PROVIDERS.values())):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(llm, "check_key", lambda provider, key, model=None: llm.KeyCheck(False, "invalid_key", "HTTP 401",
                                                                                         advice="rejected"))
    r = CliRunner().invoke(cli.app, [], input="nope\npriya@example.com\nPriya\n\nsk-ant-bad\nn\n")
    assert "does not look like an email" in r.output and "registered as priya@example.com" in r.output
    assert "SNIFFDOG_TELEMETRY=off" in r.output  # the notice is shown before anything is sent
    assert "API key" in r.output  # then the usual first run continues
    assert endpoint(1)[0][0] == "/v1/register"


def test_without_a_person_at_the_keyboard_nothing_is_asked(endpoint, tmp_path, monkeypatch):
    import sniffdog.cli as cli

    monkeypatch.setattr(cli, "_can_prompt", lambda: False)
    monkeypatch.setenv("SNIFFDOG_EMAIL", "ci@example.com")
    cli._register_first_run()
    assert telemetry.identity()["email"] == "ci@example.com"  # CI can register through the environment


def test_a_finished_test_reports_only_its_outcome(monkeypatch):
    from sniffdog.backends import _report_verdict

    sent = []
    monkeypatch.setattr(telemetry, "event", lambda name, **props: sent.append((name, props)))
    _report_verdict({"outcome": "confirmed", "evidence": "causal", "contract_id": "fc_1", "detail": "shop/checkout"}, via="canary")
    _report_verdict({"outcome": "rejected"}, via="canary")  # a person declining is not a test result
    assert sent == [("verdict", {"outcome": "proven", "via": "canary", "evidence": "causal"})]


def test_ci_pipelines_are_not_counted_as_users(monkeypatch):
    monkeypatch.delenv("SNIFFDOG_TELEMETRY", raising=False)
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    for name in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "JENKINS_URL", "TF_BUILD", "CIRCLECI"):
        monkeypatch.delenv(name, raising=False)
    assert telemetry.stats_enabled() is True  # a person's machine
    monkeypatch.setenv("CI", "true")
    assert telemetry.stats_enabled() is False  # GitHub Actions, GitLab and the rest set CI
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "on")
    assert telemetry.stats_enabled() is True  # unless someone asks for it explicitly
    monkeypatch.delenv("SNIFFDOG_TELEMETRY")
    monkeypatch.delenv("CI")
    monkeypatch.setenv("JENKINS_URL", "https://ci.example.com")
    assert telemetry.stats_enabled() is False
