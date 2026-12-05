"""Instructions that suit the model answering this call.

Every model gets the same core instructions (the agent's system prompt). On top of them each model family gets
a short overlay in the style that family follows best: prompts do not carry over cleanly between models (the same
wording can swing a model's accuracy by tens of points), and vendors publish what works for theirs.

The overlay is chosen on every model call, for the model that actually answers it: a session that falls back
from Claude to Groq mid-way gets Groq's overlay from that call on. The middleware therefore sits inside the
fallback middleware (later in the list), where `request.model` is the model being tried.

    SNIFFDOG_MODEL_PROMPTS=off      the core instructions only, for every model
    SNIFFDOG_PLAYBOOK=on|off|auto   the triage playbook (see playbook.py); auto: small local models only
"""

from __future__ import annotations

import os
import re

from .playbook import PLAYBOOK
from .playbook import wanted as playbook_wanted

# Per family. Sources: Anthropic's Claude prompting guidance (calm wording, no shouting; current models overreact
# to "CRITICAL"/"MUST"), OpenAI's GPT-4.1/5 agent guidance (persistence, tools instead of guessing, planning between
# calls: close to +20% on its agentic evals), and the tool-calling failures open models show (calls written as text,
# several at once, invented arguments).
OVERLAYS = {
    "claude": """
# Working style
Check with the tools before you conclude, and say plainly when the evidence is missing or ambiguous. Keep the
investigation proportionate: stop once one cause explains every symptom.""",
    "openai": """
# Working style
- Keep going until the question is resolved: do not end your turn with the cause still unconfirmed.
- If you are unsure about the cluster's state, use the tools to find out. Do not guess.
- Before each tool call, plan briefly what you expect to learn; after it, reflect on what it showed.""",
    "gemini": """
# Working style
Use the tools to confirm facts before stating them. Name the specific log line, event or metric behind every
claim, and stop once one cause explains every symptom.""",
    "open": """
# Tool calls
Call tools only through the function-calling interface, one or two at a time, with arguments taken from what you
have seen (exact pod, deployment and namespace names). Never write a tool call as plain text, and never invent a
name you have not seen in a tool result.""",
    "small": """
# Tool calls
Call one or two tools at a time, with exact names from earlier results. Do not repeat a call you already made.""",
}

_SIZE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*b\b")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal", ":11434", ":1234")


def model_id(model) -> str:
    """The id a LangChain chat model was built with ('' when it does not say)."""
    for attr in ("model_name", "model", "model_id", "deployment_name"):
        value = getattr(model, attr, None)
        if isinstance(value, str) and value:
            return value
    return ""


def _base_url(model) -> str:
    for attr in ("openai_api_base", "base_url", "api_base"):
        value = getattr(model, attr, None)
        if value:
            return str(value)
    return ""


def family(model=None, spec: str = "") -> str:
    """claude | openai | gemini | small | open | '' (unknown: no overlay), from the model object or a spec."""
    ident = (spec or model_id(model)).lower()
    provider = (getattr(model, "_llm_type", "") or "").lower() if model is not None else ""
    local = ident.startswith("local:") or "bloodhound" in ident or any(h in _base_url(model) for h in _LOCAL_HOSTS)
    size = _SIZE.search(ident.split(":", 1)[-1])
    small = local or (size is not None and float(size.group(1)) <= 9)
    if "claude" in ident or "anthropic" in provider:
        return "claude"
    if small:
        return "small"
    if re.search(r"(^|[:/])(gpt|o\d|chatgpt)", ident) or (provider.startswith("openai") and not ident):
        return "openai"
    if "gemini" in ident or "google" in provider:
        return "gemini"
    if ident:
        return "open"  # Groq, Together, Mistral, DeepSeek and other open-weight models behind an API
    return ""


def overlay(model=None, spec: str = "") -> str:
    """The text added to the core instructions for this model."""
    if os.getenv("SNIFFDOG_MODEL_PROMPTS", "on").strip().lower() in ("off", "0", "false", "no"):
        return ""
    fam = family(model, spec)
    text = OVERLAYS.get(fam, "")
    # the playbook: on for small models by default, or wherever SNIFFDOG_PLAYBOOK says
    if playbook_wanted("local:" if fam == "small" else (spec or model_id(model))):
        text = PLAYBOOK + text
    return text


def model_prompts(tree: dict | None = None):
    """Middleware: append the answering model's overlay, then what Sniffdog has learned (evolve/harness.py), to the
    system message on every call. Read on every call, so a lesson learned in the background applies from the next
    call, and an undone one stops applying."""
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import SystemMessage

    def _with_overlay(request):
        from .evolve import harness

        extra = overlay(request.model) + harness.prompt_text(tree)
        if not extra:
            return request
        current = request.system_message
        text = current.content if current is not None and isinstance(current.content, str) else ""
        if current is not None and not isinstance(current.content, str):
            return request  # structured content (cache blocks): leave it as built
        return request.override(system_message=SystemMessage(content=text.rstrip() + "\n" + extra))

    class ModelPrompts(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            return handler(_with_overlay(request))

        async def awrap_model_call(self, request, handler):
            return await handler(_with_overlay(request))

    return ModelPrompts()
