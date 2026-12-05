"""Instructions that suit the model answering each call (sniffdog/prompting.py)."""

import asyncio

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from sniffdog import prompting
from sniffdog.agent import Session, build_agent, turn
from .test_llm import ProviderError

from .test_agent import Policy, backend, fake_cluster  # noqa: F401  (backend is a fixture)


class Named(Policy):
    """A scripted model that says which model it is, the way provider classes do."""

    model_name: str = ""


@pytest.mark.parametrize("spec, fam", [
    ("anthropic:claude-haiku-5-5", "claude"),
    ("anthropic:claude-opus-5-5", "claude"),
    ("openai:gpt-5.4-mini", "openai"),
    ("openai:o4-mini", "openai"),
    ("google_genai:gemini-3-flash", "gemini"),
    ("groq:llama-3.3-70b-versatile", "open"),
    ("groq:openai/gpt-oss-120b", "openai"),  # OpenAI-trained, so its guidance applies
    ("groq:qwen/qwen3-32b", "open"),
    ("groq:llama-3.1-8b-instant", "small"),
    ("local:bloodhound-agent-4b", "small"),
    ("local:qwen3:4b", "small"),
    ("ollama:qwen3:4b", "small"),
    ("", ""),
])
def test_each_model_family_is_recognised(spec, fam):
    assert prompting.family(spec=spec) == fam


def test_real_provider_objects_are_recognised(monkeypatch):
    from langchain_anthropic import ChatAnthropic
    from langchain_openai import ChatOpenAI

    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    assert prompting.family(ChatAnthropic(model="claude-haiku-5-5")) == "claude"
    assert prompting.family(ChatOpenAI(model="gpt-5.4-mini")) == "openai"
    # a local OpenAI-compatible server (mistral.rs, Ollama, llama.cpp) is small whatever the model is called
    assert prompting.family(ChatOpenAI(model="whatever", base_url="http://localhost:1234/v1")) == "small"


def test_the_playbook_goes_to_small_models_only_unless_asked(monkeypatch):
    monkeypatch.delenv("SNIFFDOG_PLAYBOOK", raising=False)
    assert "Triage playbook" in prompting.overlay(spec="local:bloodhound-agent-4b")
    assert "Triage playbook" not in prompting.overlay(spec="anthropic:claude-haiku-5-5")
    monkeypatch.setenv("SNIFFDOG_PLAYBOOK", "on")
    assert "Triage playbook" in prompting.overlay(spec="anthropic:claude-haiku-5-5")
    monkeypatch.setenv("SNIFFDOG_PLAYBOOK", "off")
    assert "Triage playbook" not in prompting.overlay(spec="local:bloodhound-agent-4b")


def test_overlays_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("SNIFFDOG_MODEL_PROMPTS", "off")
    assert prompting.overlay(spec="openai:gpt-5.4-mini") == ""


def _seen(store):
    def decide(messages):
        store.append(messages[0].content)
        return AIMessage(content="ok")
    return decide


def test_the_agent_gives_each_model_its_own_instructions(backend):  # noqa: F811
    seen = []
    agent = build_agent(Named(decide=_seen(seen), model_name="gpt-5.4-mini"),
                        Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    asyncio.run(turn(agent, "t1", "hi", approve=None, on_message=lambda m: None))
    assert "You are Sniffdog" in seen[0]  # the core instructions stay
    assert "Keep going until the question is resolved" in seen[0]
    assert "Triage playbook" not in seen[0]


def test_a_fallback_model_gets_its_own_instructions_not_the_primarys(backend):  # noqa: F811
    def broken(messages):
        raise ProviderError(402)

    seen = []
    agent = build_agent(Named(decide=broken, model_name="claude-haiku-5-5"),
                        Session(backend=backend, cluster=fake_cluster()), InMemorySaver(),
                        fallbacks=[("local:bloodhound-agent-4b",
                                    Named(decide=_seen(seen), model_name="bloodhound-agent-4b"))],
                        primary_spec="anthropic:claude-haiku-5-5")
    asyncio.run(turn(agent, "t1", "checkout is down", approve=None, on_message=lambda m: None))
    assert "Triage playbook" in seen[0]  # the local fallback answered, with the small-model overlay
    assert "Check with the tools before you conclude" not in seen[0]  # not Claude's


def test_unknown_models_get_the_core_instructions_only(backend):  # noqa: F811
    seen = []
    agent = build_agent(Policy(decide=_seen(seen)), Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    asyncio.run(turn(agent, "t1", "hi", approve=None, on_message=lambda m: None))
    assert "# Working style" not in seen[0] and "Triage playbook" not in seen[0]
