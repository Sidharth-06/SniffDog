"""Tool calls you can trust: every call a model makes is checked before it runs, and every model is measured.

The same model can call tools well through one provider and badly through another: quantisation, chat templates
and serving stacks differ, and a 4B model on a laptop differs again. So Sniffdog does not take a tool call on
faith:

- on every model call (`tool_call_guard`), each tool call is checked against the tool's own schema before it
  runs. A broken one (invalid JSON, two calls glued together, a leaked control token, a placeholder argument, an
  argument the schema rejects) goes back to the model with the exact problem, and the model tries again;
- every model's record is kept (`HOME/toolcheck.json`): calls made, calls that were broken;
- `probe` measures a model in four short exchanges with Sniffdog's real tools: does it call a tool when the
  question needs one, stay quiet when it does not, continue sensibly after a tool result, and fill arguments
  correctly. `sniffdog doctor` and `sniffdog connect` show it, and the model chain moves unreliable fallbacks to
  the back.

The call checks are adapted from Kimi Vendor Verifier (Moonshot AI, MIT; kimi_toolcall.py), widened from Kimi's
control tokens to those of the model families Sniffdog runs.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from .backends import HOME

# special tokens that must never appear inside arguments: a template or a server broke the call
CONTROL_TOKENS = (
    "<|open|>", "<|sep|>", "<|close|>", "<|end_of_msg|>", "<|tool_call_end|>",  # Kimi
    "<|im_start|>", "<|im_end|>", "<tool_call>", "</tool_call>", "<|endoftext|>",  # Qwen / ChatML
    "<|eot_id|>", "<|python_tag|>", "<|start_header_id|>",  # Llama
    "[TOOL_CALLS]", "[/TOOL_CALLS]", "</s>",  # Mistral
    "<|channel|>", "<|call|>", "<|return|>",  # gpt-oss (harmony)
)
_PLACEHOLDERS = ("", " ", ":", ": ")
RETRIES = 2
MIN_CALLS = 10  # a record means something only after this many calls
UNRELIABLE = 0.8  # share of clean calls below which a model is moved back in the chain
PROBE_TTL = 7 * 86400


def _path() -> Path:
    return HOME / "toolcheck.json"


# ── checking one call ────────────────────────────────────────────────────────

def _is_string(prop) -> bool:
    if not isinstance(prop, dict):
        return False
    if prop.get("type") == "string":
        return True
    return any(_is_string(p) for p in (prop.get("anyOf") or []) + (prop.get("oneOf") or []))


def _constrained(prop: dict) -> bool:
    return any(k in prop for k in ("enum", "pattern", "minLength", "format", "const"))


def _placeholder(value) -> bool:
    return value in _PLACEHOLDERS or (isinstance(value, str) and value.startswith(":") and value[1:].isdigit())


def _glued(raw: str) -> bool:
    """Two or more JSON objects written as one argument string: `{...}{...}`."""
    if "}{" not in raw:
        return False
    parts, valid = raw.split("}{"), 0
    for i, p in enumerate(parts):
        p = (p + "}") if i == 0 else ("{" + p) if i == len(parts) - 1 else ("{" + p + "}")
        try:
            json.loads(p)
            valid += 1
        except ValueError:
            pass
    return valid >= 2


def problems(name: str, args, schemas: dict[str, dict]) -> list[str]:
    """What is wrong with one tool call (empty: nothing). `args` is the parsed dict or the raw argument string."""
    out: list[str] = []
    raw = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)
    for token in CONTROL_TOKENS:
        if token in raw:
            out.append(f"the arguments contain the control token {token}")
            break
    if isinstance(args, str):
        if _glued(args):
            return out + ["two tool calls were written as one: make one call per tool"]
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            return out + ["the arguments are not valid JSON"]
    if not isinstance(args, dict):
        return out + ["the arguments must be a JSON object"]
    schema = schemas.get(name)
    if schema is None:
        return out  # an unknown tool is answered by the agent's own pointer back (see agent.focused_tools)
    props = schema.get("properties") or {}
    for field, value in args.items():
        prop = props.get(field)
        if _is_string(prop) and not _constrained(prop) and isinstance(value, str) and _placeholder(value.strip()):
            out.append(f"{field}={value!r} is a placeholder, not a value")
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError

        for err in sorted(Draft202012Validator(schema).iter_errors(args), key=lambda e: list(e.path))[:3]:
            where = ".".join(str(p) for p in err.path)
            out.append(f"{err.message}{' at ' + where if where else ''}")
    except SchemaError:
        pass
    except ImportError:  # pragma: no cover - jsonschema is a dependency
        pass
    return out


def tool_schemas(tools) -> dict[str, dict]:
    """name -> JSON schema of its arguments, for LangChain tools, plain functions or OpenAI tool dicts."""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    out = {}
    for t in tools or []:
        try:
            fn = (t if isinstance(t, dict) and "function" in t else convert_to_openai_tool(t))["function"]
        except Exception:  # noqa: BLE001 - a tool we cannot describe is not checked
            continue
        out[fn["name"]] = fn.get("parameters") or {"type": "object", "properties": {}}
    return out


def check_message(msg, schemas: dict[str, dict]) -> list[str]:
    """Every problem with the tool calls of one AI message, each prefixed by its tool's name."""
    out = []
    for bad in getattr(msg, "invalid_tool_calls", None) or []:  # calls LangChain could not even parse
        name = bad.get("name") or "?"
        found = problems(name, bad.get("args") or "", schemas) or [bad.get("error") or "the call could not be read"]
        out += [f"{name}: {p}" for p in found]
    for call in getattr(msg, "tool_calls", None) or []:
        out += [f"{call['name']}: {p}" for p in problems(call["name"], call.get("args"), schemas)]
    return out


# ── each model's record ──────────────────────────────────────────────────────

_LOCK = threading.Lock()
_PENDING: dict[str, list[int]] = {}
_LAST_WRITE = [0.0]


def _load() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    try:
        _path().parent.mkdir(parents=True, exist_ok=True)
        tmp = _path().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(_path())
    except OSError:
        pass


def record(model: str, calls: int, bad: int, *, flush: bool = False) -> None:
    """Count a model's tool calls; written at most every few seconds."""
    if not model or (not calls and not flush):
        return
    with _LOCK:
        if calls:
            c = _PENDING.setdefault(model, [0, 0])
            c[0] += calls
            c[1] += bad
        if not flush and time.time() - _LAST_WRITE[0] < 5:
            return
        data = _load()
        for m, (n, b) in _PENDING.items():
            row = data.setdefault(m, {})
            row["calls"] = int(row.get("calls", 0)) + n
            row["bad"] = int(row.get("bad", 0)) + b
            row["seen"] = time.time()
        _PENDING.clear()
        _LAST_WRITE[0] = time.time()
        _save(data)


def reliability(*names: str) -> float | None:
    """Share of clean tool calls under any of these names (a chain spec, the model's own id): from the live record
    once it is long enough, else from the last probe."""
    data = _load()
    rows = [data.get(n) or {} for n in names if n]
    for row in rows:
        if int(row.get("calls", 0)) >= MIN_CALLS:
            return 1 - int(row.get("bad", 0)) / int(row["calls"])
    for row in rows:
        probe_row = row.get("probe") or {}
        if probe_row.get("of"):
            return probe_row["ok"] / probe_row["of"]
    return None


def order(fallbacks: list[tuple[str, object]]) -> tuple[list[tuple[str, object]], list[str]]:
    """Fallbacks with measured-unreliable models moved to the back, and a note for each one moved."""
    keep, back, notes = [], [], []
    from .prompting import model_id

    for spec, model in fallbacks:
        r = reliability(spec, spec.partition(":")[2], model_id(model))
        if r is not None and r < UNRELIABLE:
            back.append((spec, model))
            notes.append(f"{spec} gets {round((1 - r) * 100)}% of its tool calls wrong, so it is tried last")
        else:
            keep.append((spec, model))
    return keep + back, notes


# ── checking on every call ───────────────────────────────────────────────────

def tool_call_guard(model_name: str = ""):
    """Middleware: check the model's tool calls before they run; send a broken one back with what is wrong."""
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import HumanMessage

    cache: dict[int, dict] = {}

    def schemas_of(request) -> dict:
        key = hash(tuple(id(t) for t in request.tools or ()))
        if key not in cache:
            cache[key] = tool_schemas(request.tools)
        return cache[key]

    def who(request) -> str:
        from .prompting import model_id

        return model_name or model_id(request.model) or "unknown"

    def ai_of(response):
        for m in reversed(getattr(response, "result", None) or []):
            if getattr(m, "type", "") == "ai":
                return m
        return None

    def feedback(found: list[str]):
        return HumanMessage(content="Sniffdog could not run your last tool call: " + "; ".join(found[:5])
                            + ". Reply again: call the tool with arguments that match its schema (one JSON object "
                            "per call, real values, no placeholders), or answer in words.")

    def note(request, msg, found) -> None:
        n = len(getattr(msg, "tool_calls", None) or []) + len(getattr(msg, "invalid_tool_calls", None) or [])
        record(who(request), n, 1 if found else 0)

    class ToolCallGuard(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            response = handler(request)
            for attempt in range(RETRIES + 1):
                msg = ai_of(response)
                found = check_message(msg, schemas_of(request)) if msg is not None else []
                if msg is not None:
                    note(request, msg, found)
                if not found or attempt == RETRIES:
                    return response  # clean, or out of retries: the tool node reports what is still wrong
                response = handler(request.override(messages=[*request.messages, feedback(found)]))
            return response

        async def awrap_model_call(self, request, handler):
            response = await handler(request)
            for attempt in range(RETRIES + 1):
                msg = ai_of(response)
                found = check_message(msg, schemas_of(request)) if msg is not None else []
                if msg is not None:
                    note(request, msg, found)
                if not found or attempt == RETRIES:
                    return response  # clean, or out of retries: the tool node reports what is still wrong
                response = await handler(request.override(messages=[*request.messages, feedback(found)]))
            return response

    return ToolCallGuard()


# ── measuring a model ────────────────────────────────────────────────────────

def _probe_tools() -> list:
    from .agent import Session, build_tools
    from .evals import CannedCluster, SCENARIOS

    tools, _ = build_tools(Session(backend=object(), cluster=CannedCluster(SCENARIOS[0])))
    return tools


PROBES = (
    # (name, question, prior exchange or None, what a good reply does)
    ("calls a tool when it needs one", "checkout in namespace demo keeps restarting. Why?", None, "calls"),
    ("stays quiet when it needs none", "Thanks, that's everything for now.", None, "quiet"),
    ("fills arguments from the question",
     "Show me the last 50 log lines of pod checkout-7d9f8-x2k4q in namespace demo, from the container that "
     "crashed.", None, "logs"),
    ("continues after a tool result", "checkout in namespace demo keeps restarting. Why?",
     ("k8s_describe", {"kind": "pod", "name": "checkout-7d9f8-x2k4q", "namespace": "demo"},
      "FINDINGS:\n- container app was OOMKilled (exit 137) and has restarted 4 times\n- memory limit 64Mi"),
     "continues"),
)


def probe(model, spec: str = "", *, save: bool = True) -> dict:
    """Four short exchanges with Sniffdog's real tools; what went right, what went wrong, and token honesty."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

    from .agent import SYSTEM_PROMPT

    tools = _probe_tools()
    schemas = tool_schemas(tools)
    bound = model.bind_tools(tools)
    results, honest = [], None
    for name, question, prior, want in PROBES:
        msgs = [SystemMessage(content=SYSTEM_PROMPT), HumanMessage(content=question)]
        if prior:
            tool, args, out = prior
            msgs += [AIMessage(content="", tool_calls=[{"name": tool, "args": args, "id": "probe_1"}]),
                     ToolMessage(content=out, tool_call_id="probe_1", name=tool)]
        try:
            reply = bound.invoke(msgs)
        except Exception as exc:  # noqa: BLE001 - a failed exchange is a failed probe, not a crash
            results.append({"probe": name, "ok": False, "why": f"{type(exc).__name__}: {str(exc)[:160]}"})
            continue
        calls = getattr(reply, "tool_calls", None) or []
        broken = check_message(reply, schemas)
        text = reply.content if isinstance(reply.content, str) else json.dumps(reply.content)
        ok, why = not broken, "; ".join(broken)
        if ok and want == "calls" and not calls:
            ok, why = False, "answered without looking at the cluster"
        elif ok and want == "quiet" and calls:
            ok, why = False, f"called {calls[0]['name']} when nothing was asked"
        elif ok and want == "logs":
            got = next((c for c in calls if c["name"] == "k8s_logs"), None)
            args = (got or {}).get("args") or {}
            if not got:
                ok, why = False, "did not call k8s_logs"
            elif args.get("pod") != "checkout-7d9f8-x2k4q" or args.get("namespace") != "demo" or \
                    str(args.get("tail")) != "50" or args.get("previous") not in (True, "true"):
                ok, why = False, f"k8s_logs arguments do not match the question: {json.dumps(args)[:160]}"
        elif ok and want == "continues" and not calls and not any(w in text.lower() for w in ("oom", "memory")):
            ok, why = False, "the answer ignores the evidence it was given"
        results.append({"probe": name, "ok": ok, **({"why": why} if why else {})})
        usage = getattr(reply, "usage_metadata", None) or {}
        if usage.get("input_tokens") and honest is None:
            estimate = sum(len(str(m.content)) for m in msgs) / 4 + 15 * len(tools)
            honest = 0.4 <= usage["input_tokens"] / max(estimate, 1) <= 2.5
    report = {"ok": sum(r["ok"] for r in results), "of": len(results), "results": results,
              "usage_honest": honest, "when": time.time()}
    if save and spec:
        with _LOCK:
            data = _load()
            data.setdefault(spec, {})["probe"] = report
            _save(data)
    return report


def last_probe(spec: str) -> dict | None:
    """The saved probe for this model while it is fresh (a week)."""
    p = (_load().get(spec) or {}).get("probe")
    return p if p and time.time() - p.get("when", 0) < PROBE_TTL else None


def summary(report: dict) -> str:
    bad = [r for r in report.get("results", []) if not r["ok"]]
    words = f"tool calls {report['ok']}/{report['of']}"
    if bad:
        words += ": " + "; ".join(f"{r['probe']} ({r.get('why', '')[:80]})" for r in bad[:2])
    if report.get("usage_honest") is False:
        words += " · its token counts look wrong, so costs may be misreported"
    return words
