"""Model access for the agent: providers, keys, a checked setup, and a fallback chain.

Keys live in the OS keychain (Windows Credential Manager, macOS Keychain, Secret Service), never in
the config file; an environment variable always wins, so CI and containers keep working. The chain
(``~/.sniffdog/llm.json``) is an ordered list of ``provider:model``: when a provider is out of credit,
rejects the key, rate-limits or goes down, the agent moves to the next one and says so.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .backends import HOME, CLIError

SERVICE = "sniffdog"


class NoModel(CLIError):
    """Nothing is set up yet (as opposed to something set up that does not work)."""

    first_run = True


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    env: str
    default_model: str
    keys_url: str
    note: str = ""


PROVIDERS: dict[str, Provider] = {p.id: p for p in (
    Provider("anthropic", "Anthropic (Claude)", "ANTHROPIC_API_KEY", "claude-haiku-5-5",
             "https://console.anthropic.com/settings/keys", "best tool use; Haiku is cheap"),
    Provider("openai", "OpenAI", "OPENAI_API_KEY", "gpt-5.4-mini", "https://platform.openai.com/api-keys"),
    Provider("groq", "Groq", "GROQ_API_KEY", "openai/gpt-oss-120b", "https://console.groq.com/keys",
             "free tier, fast; daily token cap"),
    Provider("google", "Google (Gemini)", "GOOGLE_API_KEY", "gemini-3.5-flash-lite",
             "https://aistudio.google.com/apikey", "free tier"),
    Provider("openrouter", "OpenRouter (many models, one key)", "OPENROUTER_API_KEY", "openai/gpt-oss-120b",
             "https://openrouter.ai/keys"),
    Provider("opencode", "OpenCode Zen", "SNIFFDOG_LLM_API_KEY", "claude-haiku-5-5",
             "https://opencode.ai/auth", "needs account credit for API use"),
)}

OPENAI_STYLE_BASE = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "opencode": "https://opencode.ai/inference/openai/v1",
}


# how each provider's keys start, most specific first: a pasted key says whose it is
_KEY_PREFIXES = (("sk-ant-", "anthropic"), ("sk-or-", "openrouter"), ("gsk_", "groq"), ("AIza", "google"),
                 ("oc_", "opencode"), ("sk-", "openai"))


def detect_provider(key: str) -> str | None:
    """The provider a key belongs to, from how it starts; None when it could be anyone's."""
    key = (key or "").strip()
    return next((provider for prefix, provider in _KEY_PREFIXES if key.startswith(prefix)), None)


# ── keys ────────────────────────────────────────────────────────────────────

def _system_keyring():
    try:
        import keyring
        from keyring.backends import fail

        return None if isinstance(keyring.get_keyring(), fail.Keyring) else keyring
    except Exception:  # noqa: BLE001 - no keychain on this machine: the private file is used
        return None


class KeyStore:
    """Where provider keys live: environment first, then the OS keychain, then a private file."""

    def __init__(self, home: Path | None = None, keyring="auto") -> None:
        self.home = Path(home or HOME)
        self.keyring = _system_keyring() if keyring == "auto" else keyring
        self.file = self.home / "llm-keys.json"

    def _file(self) -> dict:
        try:
            return json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def set(self, provider: str, key: str) -> None:
        if self.keyring is not None:
            self.keyring.set_password(SERVICE, provider, key)
            return
        data = {**self._file(), provider: key}
        self.home.mkdir(parents=True, exist_ok=True)
        self.file.write_text(json.dumps(data), encoding="utf-8")
        try:
            os.chmod(self.file, 0o600)
        except OSError:
            pass

    def get(self, provider: str) -> str | None:
        env = PROVIDERS[provider].env if provider in PROVIDERS else ""
        if env and os.getenv(env):
            return os.environ[env]
        if self.keyring is not None:
            value = self.keyring.get_password(SERVICE, provider)
            if value:
                return value
        return self._file().get(provider)

    def where(self, provider: str) -> str | None:
        env = PROVIDERS[provider].env if provider in PROVIDERS else ""
        if env and os.getenv(env):
            return f"environment ({env})"
        if self.keyring is not None and self.keyring.get_password(SERVICE, provider):
            return "keychain"
        if provider in self._file():
            return f"file {self.file}"
        return None

    def delete(self, provider: str) -> None:
        if self.keyring is not None:
            try:
                self.keyring.delete_password(SERVICE, provider)
            except Exception:  # noqa: BLE001 - nothing stored there
                pass
        data = self._file()
        if data.pop(provider, None) is not None:
            self.file.write_text(json.dumps(data), encoding="utf-8")


# ── the chain ───────────────────────────────────────────────────────────────

@dataclass
class LLMConfig:
    chain: list[str] = field(default_factory=list)
    budget_usd: float | None = None
    prices: dict[str, list[float]] = field(default_factory=dict)  # model -> [input, output] USD per 1M tokens
    local_url: str = ""  # an OpenAI-compatible server on this machine, chosen with `sniffdog connect`

    @staticmethod
    def path() -> Path:
        return HOME / "llm.json"

    @classmethod
    def load(cls, path: Path | None = None) -> "LLMConfig":
        try:
            data = json.loads(Path(path or cls.path()).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        return cls(chain=list(data.get("chain") or []), budget_usd=data.get("budget_usd"),
                   prices={k: list(v) for k, v in (data.get("prices") or {}).items()},
                   local_url=str(data.get("local_url") or ""))

    def save(self, path: Path | None = None) -> Path:
        p = Path(path or self.path())
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {"chain": self.chain, **({"budget_usd": self.budget_usd} if self.budget_usd is not None else {}),
                **({"prices": self.prices} if self.prices else {}),
                **({"local_url": self.local_url} if self.local_url else {})}
        p.write_text(json.dumps(data, indent=1), encoding="utf-8")
        return p


def resolve_chain(env, config: LLMConfig) -> list[str]:
    """SNIFFDOG_AGENT_MODEL (one spec, or several separated by commas) overrides the saved chain."""
    raw = (env.get("SNIFFDOG_AGENT_MODEL") or "").strip()
    if raw:
        return [s.strip() for s in raw.split(",") if s.strip()]
    return list(config.chain)


def effective_chain(env, config: LLMConfig) -> list[str]:
    """What the agent will use: SNIFFDOG_AGENT_MODEL, else the saved chain, else the first provider whose key is
    already in the environment, so a machine with a key exported needs no setup at all.

    Local first: when a bloodhound model is being served on this machine (mistral.rs or Ollama), it leads the chain
    and the API models stay behind it as fallbacks. SNIFFDOG_LOCAL=off turns that off; an explicit
    SNIFFDOG_AGENT_MODEL is always taken as it is."""
    if (env.get("SNIFFDOG_AGENT_MODEL") or "").strip():
        return resolve_chain(env, config)
    chain = list(config.chain) or next(([f"{p.id}:{p.default_model}"] for p in PROVIDERS.values() if env.get(p.env)),
                                       [])
    if (env.get("SNIFFDOG_LOCAL") or "").strip().lower() not in ("off", "0", "no", "false"):
        found = find_local(env)
        if found:
            spec = f"local:{found[1]}"
            chain = [spec, *(s for s in chain if s != spec)]
    return chain


# ── a model served on this machine ──────────────────────────────────────────

LOCAL_SERVERS = (("mistral.rs", "http://127.0.0.1:1234/v1"), ("Ollama", "http://127.0.0.1:11434/v1"))
_LOCAL: dict[str, tuple[str, str, str] | None] = {}


def find_local(env=None, timeout: float = 0.4) -> tuple[str, str, str] | None:
    """(url, model id, server name) of a bloodhound model served on this machine, or None. Asked once per process:
    a closed port answers in milliseconds, so this costs nothing when there is no local model."""
    env = os.environ if env is None else env
    wanted = (env.get("SNIFFDOG_LOCAL_MODEL") or "").strip()
    configured = (env.get("SNIFFDOG_LOCAL_URL") or "").strip()
    key = f"{configured}|{wanted}"
    if key in _LOCAL:
        return _LOCAL[key]
    import httpx

    found = None
    for name, url in ((("configured", configured),) if configured else ()) + LOCAL_SERVERS:
        try:
            ids = [m.get("id", "") for m in httpx.get(url.rstrip("/") + "/models", timeout=timeout).json().get("data")
                   or []]
        except Exception:  # noqa: BLE001 - nothing listening, or not an OpenAI-style server
            continue
        pick = (wanted if wanted in ids else "") or next((i for i in ids if "bloodhound" in i.lower()), "")
        if pick:
            found = (url, pick, name)
            break
    _LOCAL[key] = found
    return found


# ── checking a key with a real call ──────────────────────────────────────────

@dataclass
class KeyCheck:
    ok: bool
    status: str  # ok | invalid_key | no_credit | no_access | rate_limited | network | error
    detail: str = ""
    models: int = 0
    advice: str = ""


def _advice(provider: str, status: str, model: str) -> str:
    p = PROVIDERS[provider]
    return {
        "invalid_key": f"The key was rejected (revoked or mistyped). Create a new key at {p.keys_url} and run "
                       "`sniffdog setup` again.",
        "no_credit": f"The account has no credit for API calls. Add credit with {p.name}, or add another "
                     "provider as a fallback.",
        "no_access": f"This key can't use {model}. Pick another model, or enable it for your account.",
        "rate_limited": "The key works but is rate limited right now (often a free-tier daily cap). Try later, "
                        "or add a fallback provider.",
        "network": f"Couldn't reach {p.name}. Check your connection or proxy; the key itself was not tested.",
        "error": f"{p.name} returned an error; the key may be fine. Try again shortly.",
    }.get(status, "")


def _status_of(code: int) -> str:
    if code < 300:
        return "ok"
    return {401: "invalid_key", 402: "no_credit", 403: "no_access", 429: "rate_limited"}.get(code, "error")


def _requests(provider: str, key: str, model: str):
    """(list-models request, one-token generation request) for a provider."""
    if provider == "anthropic":
        h = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        return (("GET", "https://api.anthropic.com/v1/models", h, None),
                ("POST", "https://api.anthropic.com/v1/messages", h,
                 {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]}))
    if provider == "google":
        base = "https://generativelanguage.googleapis.com/v1beta"
        return (("GET", f"{base}/models?key={key}", {}, None),
                ("POST", f"{base}/models/{model}:generateContent?key={key}", {"content-type": "application/json"},
                 {"contents": [{"parts": [{"text": "ok"}]}], "generationConfig": {"maxOutputTokens": 1}}))
    base = OPENAI_STYLE_BASE[provider]
    h = {"Authorization": f"Bearer {key}", "content-type": "application/json"}
    models_url = "https://opencode.ai/inference/v1/models" if provider == "opencode" else f"{base}/models"
    if provider == "opencode" and model.startswith("claude-"):
        gen = ("POST", "https://opencode.ai/inference/anthropic/v1/messages", {**h, "x-api-key": key,
                                                                                "anthropic-version": "2023-06-01"},
               {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]})
    else:
        gen = ("POST", f"{base}/chat/completions", h,
               {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]})
    return ("GET", models_url, h, None), gen


def check_key(provider: str, key: str, *, model: str | None = None, http: httpx.Client | None = None) -> KeyCheck:
    """List models (does the key work?), then one 1-token call with the model (credit, access)."""
    model = model or PROVIDERS[provider].default_model
    client = http or httpx.Client(timeout=20)
    listing, generate = _requests(provider, key, model)
    try:
        method, url, headers, body = listing
        r = client.request(method, url, headers=headers, json=body)
        status = _status_of(r.status_code)
        if status != "ok":
            return KeyCheck(False, status, _error_text(r), advice=_advice(provider, status, model))
        try:
            data = r.json()
            count = len(data.get("data") or data.get("models") or [])
        except ValueError:
            count = 0
        method, url, headers, body = generate
        g = client.request(method, url, headers=headers, json=body)
        status = _status_of(g.status_code)
        if status != "ok":
            return KeyCheck(False, status, _error_text(g), models=count, advice=_advice(provider, status, model))
        return KeyCheck(True, "ok", f"{model} answered", models=count)
    except httpx.HTTPError as exc:
        return KeyCheck(False, "network", type(exc).__name__, advice=_advice(provider, "network", model))
    finally:
        if http is None:
            client.close()


def _error_text(r: httpx.Response) -> str:
    try:
        body = r.json()
        err = body.get("error") if isinstance(body, dict) else None
        msg = err.get("message") if isinstance(err, dict) else (err or body.get("message"))
        return f"HTTP {r.status_code}: {str(msg)[:160]}"
    except ValueError:
        return f"HTTP {r.status_code}"


# ── failing over ────────────────────────────────────────────────────────────

def provider_failure(exc: BaseException) -> tuple[str, bool] | None:
    """(reason, sticky) when another provider could succeed where this one failed; None otherwise.

    Sticky failures (bad key, no credit, no access) skip the provider for the rest of the session.
    A 400 is the request's fault, not the provider's, so it is never hidden by switching.
    """
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        if status == 401:
            return "invalid key", True
        if status == 402:
            return "no credit", True
        if status == 403:
            return "no access", True
        if status == 429:
            return "rate limited", False
        if status >= 500:
            return f"provider error {status}", False
        return None
    name = type(exc).__name__
    if isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)) or name in (
            "APIConnectionError", "APITimeoutError", "ConnectError", "ReadTimeout"):
        return "unreachable", False
    return None


def explain_failure(exc: BaseException) -> str:
    """A failed model call as one sentence a person can act on (the raw error follows it, shortened)."""
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    name = type(exc).__name__
    what = {
        401: "The model provider rejected the API key. Run `sniffdog setup` to replace it.",
        402: "The model provider account has no credit. Add credit, or add a fallback with `sniffdog setup`.",
        403: "This API key can't use that model. Pick another with `sniffdog setup --provider <name> --model <model>`.",
        404: "The model provider doesn't know that model. Check its name with `sniffdog setup --show`.",
        429: "The model provider is rate limiting this key. Wait a moment, or add a fallback with `sniffdog setup`.",
    }.get(status if isinstance(status, int) else None)
    if what is None and isinstance(status, int) and status >= 500:
        what = f"The model provider had an error ({status}). Try again; a fallback (`sniffdog setup`) covers outages."
    if what is None and (isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)) or name in (
            "APIConnectionError", "APITimeoutError", "ConnectError", "ReadTimeout", "ConnectTimeout")):
        what = "Couldn't reach the model provider. Check your connection or proxy, then ask again."
    detail = re.sub(r"\s+", " ", str(exc)).strip()[:200]
    if what is None:
        return f"That didn't work: {detail or name}"
    return f"{what} ({detail})" if detail else what


def fallback_middleware(primary_spec: str, fallbacks: list[tuple[str, object]], on_switch=None):
    """Try the primary model, then each fallback, on provider failures; announce each switch once."""
    from langchain.agents.middleware import AgentMiddleware

    class FallbackModels(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.dead: dict[str, str] = {}
            self.announced: str | None = None

        def _candidates(self):
            return [(primary_spec, None), *fallbacks]

        def _note(self, used: str, reason: str | None) -> None:
            if used != primary_spec and used != self.announced and on_switch:
                on_switch(primary_spec, used, reason or self.dead.get(primary_spec, "unavailable"))
            self.announced = used if used != primary_spec else None

        def _plan(self):
            live = [(s, m) for s, m in self._candidates() if s not in self.dead]
            return live or self._candidates()[-1:]  # everything is dead: let the last one raise

        def wrap_model_call(self, request, handler):
            reason, last_exc = None, None
            plan = self._plan()
            for i, (spec, model) in enumerate(plan):
                try:
                    out = handler(request if model is None else request.override(model=model))
                    self._note(spec, reason)
                    return out
                except Exception as exc:  # noqa: BLE001 - classified below
                    failure = provider_failure(exc)
                    if failure is None or i == len(plan) - 1:
                        raise
                    reason, sticky = failure
                    if sticky:
                        self.dead[spec] = reason
                    last_exc = exc
            raise last_exc  # pragma: no cover - the loop always returns or raises

        async def awrap_model_call(self, request, handler):
            reason = None
            plan = self._plan()
            for i, (spec, model) in enumerate(plan):
                try:
                    out = await handler(request if model is None else request.override(model=model))
                    self._note(spec, reason)
                    return out
                except Exception as exc:  # noqa: BLE001 - classified below
                    failure = provider_failure(exc)
                    if failure is None or i == len(plan) - 1:
                        raise
                    reason, sticky = failure
                    if sticky:
                        self.dead[spec] = reason
            raise RuntimeError("no model available")  # pragma: no cover

    return FallbackModels()


# ── building models ─────────────────────────────────────────────────────────

def build_model(spec: str, *, keys: KeyStore | None = None):
    """A chat model for ``provider:model``, with its key from the environment, keychain or key file."""
    from .backends import CLIError

    provider, _, name = spec.partition(":")
    if provider == "local":
        # a model on this machine (Ollama, llama.cpp's server, vLLM...): its OpenAI-compatible API, no key, nothing
        # leaves the machine. SNIFFDOG_LOCAL_URL points elsewhere; temperature 0 keeps tool calls steady.
        from langchain_openai import ChatOpenAI

        found = find_local()
        url = os.getenv("SNIFFDOG_LOCAL_URL") or LLMConfig.load().local_url or (found[0] if found else
                                                                               LOCAL_SERVERS[0][1])
        return ChatOpenAI(model=name or (found[1] if found else "bloodhound"), api_key="local", base_url=url,
                          temperature=0, max_retries=0, timeout=120)  # a failure hands over to the API fallback
    if provider not in PROVIDERS:  # ollama:..., or anything LangChain knows by itself
        from langchain.chat_models import init_chat_model

        return init_chat_model(spec)
    if not name:
        raise CLIError(f"'{spec}' names no model; use {provider}:{PROVIDERS[provider].default_model}")
    key = (keys or KeyStore()).get(provider)
    if not key:
        raise CLIError(f"no {PROVIDERS[provider].name} key. Run `sniffdog setup` (or set {PROVIDERS[provider].env}).")
    if provider == "anthropic" or (provider == "opencode" and name.startswith("claude-")):
        from langchain_anthropic import ChatAnthropic

        # Thinking blocks are signed against the exact message prefix; the approval middleware rewrites that
        # prefix, so a replayed block is rejected (400) right after the human approves. Off unless asked for.
        think = os.getenv("SNIFFDOG_AGENT_THINKING", "off").strip().lower()
        extra = {"thinking": {"type": "adaptive"}} if think in ("adaptive", "on") else {
            "thinking": {"type": "disabled"}}
        base = {"base_url": "https://opencode.ai/inference/anthropic"} if provider == "opencode" else {}
        return ChatAnthropic(model=name, api_key=key, max_tokens=4096, max_retries=3, timeout=90, **base, **extra)
    from langchain_openai import ChatOpenAI

    base_url = ("https://generativelanguage.googleapis.com/v1beta/openai/" if provider == "google"
                else OPENAI_STYLE_BASE[provider])
    return ChatOpenAI(model=name, api_key=key, base_url=base_url, max_retries=3, timeout=60)


@dataclass
class Chain:
    primary_spec: str
    primary: object
    fallbacks: list[tuple[str, object]]
    skipped: list[str]
    notes: list[str] = field(default_factory=list)  # why the order differs from the configured one

    @property
    def specs(self) -> list[str]:
        return [self.primary_spec, *(s for s, _ in self.fallbacks)]


def plan_chain(specs: list[str], *, keys: KeyStore | None = None) -> tuple[list[str], list[str], list[str]]:
    """(usable specs, skipped, errors) without importing a model library: does each model have what it needs?

    The chat checks this before it opens, so a missing key is said at once and not after the first question."""
    keys = keys or KeyStore()
    usable, skipped, errors = [], [], []
    for spec in specs:
        provider, _, name = spec.partition(":")
        problem = None
        if provider in PROVIDERS and not name:
            problem = f"'{spec}' names no model; use {provider}:{PROVIDERS[provider].default_model}"
        elif provider in PROVIDERS and not keys.get(provider):
            problem = f"no {PROVIDERS[provider].name} key. Run `sniffdog setup` (or set {PROVIDERS[provider].env})."
        if problem:
            skipped.append(f"{spec} (no key)" if "key" in problem else f"{spec} ({problem})")
            errors.append(problem)
        else:
            usable.append(spec)
    return usable, skipped, errors


def make_chain(specs: list[str], *, keys: KeyStore | None = None) -> Chain:
    """Models for the chain, in order. Entries whose key is missing are skipped (and listed), not fatal."""
    from .backends import CLIError

    if not specs:
        raise NoModel("no model configured. Run `sniffdog setup` and paste an API key (it takes a minute), "
                      "or set SNIFFDOG_AGENT_MODEL=provider:model.")
    keys = keys or KeyStore()
    built, skipped, errors = [], [], []
    for spec in specs:
        try:
            built.append((spec, build_model(spec, keys=keys)))
        except CLIError as exc:
            skipped.append(f"{spec} (no key)" if "key" in str(exc) else f"{spec} ({exc})")
            errors.append(str(exc))
    if not built:
        raise CLIError(errors[0] if len(errors) == 1 else "none of the configured models can be used: "
                       + "; ".join(errors))
    (primary_spec, primary), *fallbacks = built
    from .toolcheck import order

    fallbacks, notes = order(fallbacks)  # measured tool-call reliability (toolcheck.py)
    return Chain(primary_spec, primary, fallbacks, skipped, notes)


def make_meter(cfg: LLMConfig | None = None):
    """A cost meter with the saved budget and any prices you set."""
    from .cost import CostMeter, Price

    cfg = cfg or LLMConfig.load()
    return CostMeter(budget_usd=cfg.budget_usd,
                     overrides={m: Price(float(v[0]), float(v[1])) for m, v in cfg.prices.items()})
