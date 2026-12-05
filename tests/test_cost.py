"""What an investigation cost, and a budget that stops a runaway loop before it spends."""

import asyncio

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from sniffdog.agent import Session, build_agent, turn
from sniffdog.cost import PRICES, BudgetExceeded, CostMeter, Price

from .test_agent import Policy, backend, fake_cluster, tool_results  # noqa: F401  (backend is a fixture)


def usage(inp, out, cache_read=0, cache_write=0):
    return {"input_tokens": inp, "output_tokens": out, "total_tokens": inp + out,
            "input_token_details": {"cache_read": cache_read, "cache_creation": cache_write}}


def test_haiku_cost_counts_cache_reads_and_writes_at_their_own_rates():
    meter = CostMeter()
    turn_cost = meter.add("claude-haiku-5-5", usage(10_000, 500, cache_read=4_000, cache_write=1_000))
    expected = (5_000 * 0.10 + 1_000 * 0.125 + 4_000 * 0.01 + 500 * 0.50) / 1e6
    assert turn_cost == pytest.approx(expected) and meter.usd == pytest.approx(expected)
    assert meter.tokens == 10_500


def test_a_long_haiku_prompt_pays_the_long_context_price():
    meter = CostMeter()
    cost = meter.add("claude-haiku-5-5", usage(120_000, 1_000))
    assert cost == pytest.approx((120_000 * 0.50 + 1_000 * 2.50) / 1e6)


def test_an_unpriced_model_still_counts_tokens_and_says_cost_unknown():
    meter = CostMeter()
    assert meter.add("openai/gpt-oss-120b", usage(2_000, 300)) is None
    assert meter.tokens == 2_300 and meter.usd == 0 and meter.unpriced == {"openai/gpt-oss-120b"}
    assert "cost unknown" in meter.summary()


def test_a_price_you_set_is_used():
    meter = CostMeter(overrides={"openai/gpt-oss-120b": Price(0.15, 0.60)})
    assert meter.add("openai/gpt-oss-120b", usage(1_000_000, 1_000_000)) == pytest.approx(0.75)


def test_the_built_in_prices_carry_their_source():
    assert {"claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-1"} <= set(PRICES)
    assert PRICES["claude-sonnet-5-5"].output == 10


def test_the_summary_reads_like_a_person_wrote_it():
    meter = CostMeter()
    meter.add("claude-haiku-5-5", usage(40_000, 1_200))
    assert meter.summary() == "41.2k tokens · $0.0046"


def _answer_with_usage(content, tool=None):
    msg = AIMessage(content=content, tool_calls=[tool] if tool else [],
                    usage_metadata=usage(50_000, 500), response_metadata={"model_name": "claude-haiku-5-5"})
    return msg


def test_the_agent_records_each_call_and_the_budget_stops_the_next_one(backend):  # noqa: F811
    def decide(messages):
        if "k8s_get" not in tool_results(messages):
            return _answer_with_usage("", {"name": "k8s_get", "args": {"kind": "pods", "namespace": "shop"},
                                           "id": "c1"})
        return _answer_with_usage("done")

    meter = CostMeter(budget_usd=0.001)  # one Haiku call at 50k tokens costs ~$0.0053
    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver(),
                        meter=meter)
    with pytest.raises(BudgetExceeded, match=r"budget of \$0\.0010"):
        asyncio.run(turn(agent, "t1", "check shop", approve=None, on_message=lambda m: None))
    assert meter.calls == 1 and meter.usd > 0.001


def test_without_a_budget_the_whole_turn_is_metered(backend):  # noqa: F811
    def decide(messages):
        if "k8s_get" not in tool_results(messages):
            return _answer_with_usage("", {"name": "k8s_get", "args": {"kind": "pods", "namespace": "shop"},
                                           "id": "c1"})
        return _answer_with_usage("done")

    meter = CostMeter()
    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver(),
                        meter=meter)
    asyncio.run(turn(agent, "t1", "check shop", approve=None, on_message=lambda m: None))
    assert meter.calls == 2 and meter.tokens == 101_000
