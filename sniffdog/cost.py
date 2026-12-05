"""What the agent's model calls cost, and a per-session budget that stops a runaway loop.

Prices are USD per million tokens. The built-in table only holds prices read from the provider's own
pricing page (with the date checked); anything else counts tokens and says the cost is unknown until
you set a price (`sniffdog setup --price <model> <input> <output>`), e.g. 0 0 for a free tier.
"""

from __future__ import annotations

from dataclasses import dataclass, field

PRICES_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
PRICES_CHECKED = "2026-11-26"


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_write: float | None = None  # 5-minute cache write; defaults to input
    cache_read: float | None = None  # cache hit; defaults to input
    long_over: int | None = None  # prompts above this many input tokens use `long`
    long: "Price | None" = None


PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(0.10, 0.50, 0.125, 0.01, long_over=100_000, long=Price(0.50, 2.50, 0.625, 0.05)),
    "claude-sonnet-5-5": Price(2.0, 10.0, 2.50, 0.10),
    "claude-opus-5-5": Price(4.0, 20.0, 5.0, 0.20),
    "claude-fable-5-1": Price(10.0, 50.0, 12.50, 0.25),
}


class BudgetExceeded(RuntimeError):
    """The session's budget is spent; the agent stops before the next model call."""


def _model_name(spec: str) -> str:
    """'anthropic:claude-haiku-5-5' -> 'claude-haiku-5-5'; a bare model name is returned as is."""
    provider, sep, name = spec.partition(":")
    return name if sep and provider in ("anthropic", "groq", "openai", "google", "openrouter", "opencode") else spec


@dataclass
class CostMeter:
    budget_usd: float | None = None
    overrides: dict[str, Price] = field(default_factory=dict)
    usd: float = 0.0
    tokens: int = 0
    calls: int = 0
    unpriced: set[str] = field(default_factory=set)

    def price_of(self, model: str) -> Price | None:
        name = _model_name(model)
        return self.overrides.get(model) or self.overrides.get(name) or PRICES.get(name)

    def add(self, model: str, usage: dict | None) -> float | None:
        """Record one model call; returns its cost in USD, or None when the model has no known price."""
        usage = usage or {}
        inp, out = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
        details = usage.get("input_token_details") or {}
        read, write = int(details.get("cache_read") or 0), int(details.get("cache_creation") or 0)
        self.calls += 1
        self.tokens += inp + out
        price = self.price_of(model)
        if price is None:
            self.unpriced.add(_model_name(model))
            return None
        if price.long is not None and price.long_over is not None and inp > price.long_over:
            price = price.long
        fresh = max(0, inp - read - write)
        cost = (fresh * price.input + write * (price.cache_write if price.cache_write is not None else price.input)
                + read * (price.cache_read if price.cache_read is not None else price.input)
                + out * price.output) / 1e6
        self.usd += cost
        return cost

    def check(self) -> None:
        if self.budget_usd is not None and self.usd >= self.budget_usd:
            raise BudgetExceeded(
                f"this session reached its budget of ${self.budget_usd:.4f} (spent ${self.usd:.4f}). Raise it with "
                "`sniffdog setup --budget <usd>`, or start a new session.")

    def summary(self) -> str:
        toks = f"{self.tokens / 1000:.1f}k tokens" if self.tokens >= 1000 else f"{self.tokens} tokens"
        if self.unpriced and not self.usd:
            return f"{toks} · cost unknown for {', '.join(sorted(self.unpriced))}"
        cost = f"${self.usd:.4f}"
        if self.unpriced:
            cost += f" + unpriced {', '.join(sorted(self.unpriced))}"
        return f"{toks} · {cost}"


def cost_middleware(meter: CostMeter):
    """Check the budget before every model call and record what each call used."""
    from langchain.agents.middleware import AgentMiddleware

    def record(request, response) -> None:
        msgs = getattr(response, "result", None) or []
        msg = msgs[-1] if isinstance(msgs, list) and msgs else response
        meta = getattr(msg, "response_metadata", None) or {}
        model = meta.get("model_name") or meta.get("model") or getattr(request.model, "model_name", None) \
            or getattr(request.model, "model", "") or "unknown"
        meter.add(str(model), getattr(msg, "usage_metadata", None))

    class Metered(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            meter.check()
            response = handler(request)
            record(request, response)
            return response

        async def awrap_model_call(self, request, handler):
            meter.check()
            response = await handler(request)
            record(request, response)
            return response

    return Metered()
