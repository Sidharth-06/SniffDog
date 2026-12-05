"""Model access: keys in the OS keychain, keys checked with a real call, and a fallback chain that tells you."""

import asyncio
import json

import httpx
import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from sniffdog.agent import Session, build_agent, turn
from sniffdog.llm import (
    PROVIDERS,
    KeyStore,
    LLMConfig,
    check_key,
    provider_failure,
    resolve_chain,
)

from .test_agent import Policy, backend, fake_cluster  # noqa: F401  (backend is a fixture)


class MemoryKeyring:
    def __init__(self):
        self.data = {}

    def set_password(self, service, user, secret):
        self.data[(service, user)] = secret

    def get_password(self, service, user):
        return self.data.get((service, user))

    def delete_password(self, service, user):
        self.data.pop((service, user), None)


# ── keys ────────────────────────────────────────────────────────────────────

def test_keys_live_in_the_keychain_not_in_the_config_file(tmp_path, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    ring = MemoryKeyring()
    store = KeyStore(home=tmp_path, keyring=ring)
    store.set("groq", "gsk_secret")
    assert store.get("groq") == "gsk_secret" and store.where("groq") == "keychain"
    assert "gsk_secret" not in "".join(p.read_text(encoding="utf-8") for p in tmp_path.glob("*") if p.is_file())
    store.delete("groq")
    assert store.get("groq") is None


def test_an_environment_variable_wins_over_a_stored_key(tmp_path, monkeypatch):
    store = KeyStore(home=tmp_path, keyring=MemoryKeyring())
    store.set("groq", "stored")
    monkeypatch.setenv("GROQ_API_KEY", "from-env")
    assert store.get("groq") == "from-env" and store.where("groq") == "environment (GROQ_API_KEY)"


def test_without_a_keychain_keys_fall_back_to_a_private_file(tmp_path, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    store = KeyStore(home=tmp_path, keyring=None)
    store.set("groq", "gsk_secret")
    assert store.get("groq") == "gsk_secret" and store.where("groq").startswith("file")
    assert (tmp_path / "llm-keys.json").exists()


# ── the chain ───────────────────────────────────────────────────────────────

def test_the_chain_comes_from_the_environment_then_the_config(tmp_path):
    cfg = LLMConfig(chain=["anthropic:claude-haiku-5-5", "groq:openai/gpt-oss-120b"])
    cfg.save(tmp_path / "llm.json")
    loaded = LLMConfig.load(tmp_path / "llm.json")
    assert resolve_chain({}, loaded) == ["anthropic:claude-haiku-5-5", "groq:openai/gpt-oss-120b"]
    assert resolve_chain({"SNIFFDOG_AGENT_MODEL": "groq:a, openai:b"}, loaded) == ["groq:a", "openai:b"]
    assert resolve_chain({}, LLMConfig()) == []


def test_every_provider_has_a_cheap_default_and_a_key_variable():
    for p in PROVIDERS.values():
        assert p.default_model and p.env and p.name


# ── checking a key with a real call ──────────────────────────────────────────

def _client(status_by_path):
    def handler(request: httpx.Request):
        for frag, (status, body) in status_by_path.items():
            if frag in request.url.path:
                return httpx.Response(status, json=body)
        return httpx.Response(404, json={})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_a_working_key_reports_ok_with_model_count():
    http = _client({"/models": (200, {"data": [{"id": "a"}, {"id": "b"}]}),
                    "/chat/completions": (200, {"choices": [{"message": {"content": "ok"}}]})})
    r = check_key("groq", "k", model="openai/gpt-oss-120b", http=http)
    assert r.ok and r.status == "ok" and r.models == 2


@pytest.mark.parametrize("status,expected", [(401, "invalid_key"), (402, "no_credit"), (403, "no_access"),
                                             (429, "rate_limited")])
def test_failures_are_named_plainly(status, expected):
    http = _client({"/models": (200, {"data": []}), "/chat/completions": (status, {"error": {"message": "x"}})})
    r = check_key("groq", "k", model="m", http=http)
    assert not r.ok and r.status == expected and r.advice


def test_a_revoked_key_is_caught_at_the_model_list():
    http = _client({"/models": (401, {"error": {"message": "invalid x-api-key"}})})
    r = check_key("anthropic", "k", model="claude-haiku-5-5", http=http)
    assert r.status == "invalid_key" and "new key" in r.advice


def test_network_trouble_is_not_blamed_on_the_key():
    def boom(request):
        raise httpx.ConnectError("no route")
    r = check_key("groq", "k", model="m", http=httpx.Client(transport=httpx.MockTransport(boom)))
    assert r.status == "network"


# ── failing over ────────────────────────────────────────────────────────────

class ProviderError(Exception):
    def __init__(self, status):
        super().__init__(f"Error code: {status}")
        self.status_code = status


def test_which_errors_fail_over():
    assert provider_failure(ProviderError(402)) == ("no credit", True)
    assert provider_failure(ProviderError(401)) == ("invalid key", True)
    assert provider_failure(ProviderError(429)) == ("rate limited", False)
    assert provider_failure(ProviderError(503)) == ("provider error 503", False)
    assert provider_failure(httpx.ConnectError("x")) == ("unreachable", False)
    assert provider_failure(ProviderError(400)) is None  # a bad request fails everywhere: no point switching


def test_the_agent_switches_provider_and_says_why(backend):  # noqa: F811
    calls = {"primary": 0}

    def broken(messages):
        calls["primary"] += 1
        raise ProviderError(402)

    switches = []
    agent = build_agent(Policy(decide=broken), Session(backend=backend, cluster=fake_cluster()), InMemorySaver(),
                        fallbacks=[("groq:backup", Policy(decide=lambda m: AIMessage(content="answer from backup")))],
                        primary_spec="anthropic:main", on_switch=lambda *a: switches.append(a))
    said = []
    for n in range(2):
        asyncio.run(turn(agent, "t1", f"q{n}", approve=None, on_message=said.append))
    assert said == ["answer from backup", "answer from backup"]
    assert switches[0] == ("anthropic:main", "groq:backup", "no credit")
    assert calls["primary"] == 1  # no credit is sticky: the dead provider is not retried every turn


def test_a_bad_request_is_not_hidden_by_failing_over(backend):  # noqa: F811
    def bad(messages):
        raise ProviderError(400)

    agent = build_agent(Policy(decide=bad), Session(backend=backend, cluster=fake_cluster()), InMemorySaver(),
                        fallbacks=[("groq:backup", Policy(decide=lambda m: AIMessage(content="nope")))],
                        primary_spec="anthropic:main")
    with pytest.raises(ProviderError):
        asyncio.run(turn(agent, "t1", "q", approve=None, on_message=lambda m: None))


def test_config_round_trips_without_secrets(tmp_path):
    cfg = LLMConfig(chain=["groq:x"], budget_usd=2.5)
    cfg.save(tmp_path / "llm.json")
    data = json.loads((tmp_path / "llm.json").read_text(encoding="utf-8"))
    assert data == {"chain": ["groq:x"], "budget_usd": 2.5}


# ── building models from stored keys ─────────────────────────────────────────

def test_a_model_is_built_with_the_stored_key(tmp_path, monkeypatch):
    from sniffdog.llm import build_model

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    store = KeyStore(home=tmp_path, keyring=MemoryKeyring())
    store.set("groq", "gsk_secret")
    m = build_model("groq:openai/gpt-oss-120b", keys=store)
    assert m.model_name == "openai/gpt-oss-120b" and "groq.com" in str(m.openai_api_base)
    assert m.openai_api_key.get_secret_value() == "gsk_secret"


def test_a_missing_key_points_at_setup(tmp_path, monkeypatch):
    from sniffdog.backends import CLIError
    from sniffdog.llm import build_model

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(CLIError, match="sniffdog setup"):
        build_model("openai:gpt-5.4-mini", keys=KeyStore(home=tmp_path, keyring=MemoryKeyring()))


def test_the_chain_skips_providers_without_keys_and_says_so(tmp_path, monkeypatch):
    from sniffdog.llm import make_chain

    for v in ("GROQ_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(v, raising=False)
    store = KeyStore(home=tmp_path, keyring=MemoryKeyring())
    store.set("groq", "gsk")
    chain = make_chain(["openai:gpt-5.4-mini", "groq:openai/gpt-oss-120b"], keys=store)
    assert chain.primary_spec == "groq:openai/gpt-oss-120b" and chain.fallbacks == []
    assert chain.skipped == ["openai:gpt-5.4-mini (no key)"]


def test_with_nothing_configured_the_agent_says_how_to_start(tmp_path):
    from sniffdog.backends import CLIError
    from sniffdog.llm import make_chain

    with pytest.raises(CLIError, match="sniffdog setup"):
        make_chain([], keys=KeyStore(home=tmp_path, keyring=MemoryKeyring()))


def test_a_failed_model_call_is_one_sentence_with_the_next_step():
    import httpx

    from sniffdog.llm import explain_failure

    class Rejected(Exception):
        status_code = 401

    class Limited(Exception):
        status_code = 429

    class Down(Exception):
        status_code = 503

    assert "sniffdog setup" in explain_failure(Rejected("invalid x-api-key")) and "rejected" in explain_failure(Rejected())
    assert "rate limiting" in explain_failure(Limited("slow down"))
    assert "503" in explain_failure(Down()) and "fallback" in explain_failure(Down())
    assert "reach" in explain_failure(httpx.ConnectError("no route"))
    odd = explain_failure(ValueError("the tool schema is wrong"))
    assert odd.startswith("That didn\'t work") and "the tool schema is wrong" in odd
