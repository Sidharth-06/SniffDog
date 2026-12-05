"""What `sniffdog chat` shows: tool lines with evidence, Markdown replies, the approval card, the transcript."""

import asyncio

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from sniffdog.agent import Session, build_agent, turn
from sniffdog.ui import ChatUI, make_console, parse_description, summarize_result

from .test_agent import Policy, backend, call, fake_cluster, tool_results  # noqa: F401  (backend is a fixture)

DESCRIPTION = (
    "Run canary fc_x1 (memory_limit) on shop/checkout\n"
    "  hypothesis: memory climbing; a larger limit stops the OOM kills\n"
    "  change:     patch_memory_limit(shop/checkout)\n"
    "  predicts:   restart_count drop_pct 80 within 300s\n"
    "  aborts if:  error_rate gt 5\n"
    "  If the prediction fails it is rolled back automatically.")


def ui_and_console():
    console = make_console(record=True, width=100, force_terminal=False, color_system=None)
    return ChatUI(console, thread="s-test", handle="alice", mode="local", model="anthropic:test"), console


def test_tool_results_are_one_quiet_line_not_a_wall_of_text():
    assert summarize_result("k8s_get", "") == "no output"
    out = summarize_result("k8s_logs", "line one\nline two\nline three")
    assert out == "line one (+2 more lines)"
    assert len(summarize_result("k8s_logs", "x" * 500)) <= 101 + 1


def test_the_approval_text_becomes_labelled_rows():
    headline, rows = parse_description(DESCRIPTION)
    assert headline.startswith("Run canary fc_x1")
    assert ("predicts", "restart_count drop_pct 80 within 300s") in rows
    assert ("aborts if", "error_rate gt 5") in rows
    assert rows[-1][0] == "note" and "rolled back automatically" in rows[-1][1]


def test_the_approval_card_shows_the_contract_and_the_answer_is_honoured():
    ui, console = ui_and_console()

    async def go(answer):
        async def ask(prompt):
            return answer
        return await ui.approve({"name": "run_canary", "description": DESCRIPTION}, ask)

    assert asyncio.run(go("y")) == {"type": "approve"}
    assert asyncio.run(go("")) == {"type": "reject", "message": "not approved"}
    assert asyncio.run(go("wait for the deploy freeze")) == {"type": "reject", "message": "wait for the deploy freeze"}
    text = console.export_text()
    assert "approval needed" in text and "shop/checkout" in text and "hypothesis" in text
    assert "aborts if" in text and "approved" in text and "rejected: wait for the deploy freeze" in text


def test_changes_are_marked_differently_from_reads_and_markdown_is_rendered():
    ui, console = ui_and_console()
    ui.tool("k8s_logs", {"pod": "checkout-1", "namespace": "shop"})
    ui.tool("run_canary", {"contract_id": "fc_x1"})
    ui.result("k8s_logs", "OOMKilled: container app exceeded its memory limit")
    ui.message("**Root cause:** the container hits its limit.\n\n- raise it 50%\n- re-verify")
    text = console.export_text()
    assert "› kubectl logs checkout-1 -n shop" in text
    assert "▲ run canary fc_x1" in text
    assert "└ OOMKilled" in text
    assert "**" not in text and "Root cause:" in text and "• raise it 50%" in text  # rendered, not raw
    assert ui.tool_count == 2 and "2 tool calls" in ui.toolbar()


def test_tool_calls_read_like_the_commands_an_sre_would_type():
    from sniffdog.ui import call_line

    assert call_line("k8s_get", {"kind": "pods", "namespace": "shop"}) == "kubectl get pods -n shop"
    assert call_line("k8s_get", {"kind": "deployments"}) == "kubectl get deployments -n default"
    assert call_line("k8s_describe", {"kind": "pod", "name": "checkout-1", "namespace": "shop"}) == \
        "kubectl describe pod checkout-1 -n shop"
    assert call_line("k8s_logs", {"pod": "checkout-1", "namespace": "shop", "previous": True, "tail": 50}) == \
        "kubectl logs checkout-1 -n shop --previous --tail 50"
    assert call_line("k8s_events", {"namespace": "shop", "name": "checkout"}) == "kubectl get events -n shop (checkout)"
    assert call_line("promql_query", {"query": "up{job='x'}"}) == "promql up{job='x'}"
    assert call_line("plan_fixes", {"incident_id": "inc-1"}) == "plan fixes for inc-1"
    assert call_line("some_new_tool", {"a": 1}) == "some new tool a=1"  # unknown tools still read sensibly


def test_only_a_change_to_the_cluster_is_marked_as_a_change():
    ui, console = ui_and_console()
    ui.tool("plan_fixes", {"incident_id": "inc-1"})
    ui.tool("report_incident", {"namespace": "shop", "deployment": "checkout", "failure_type": "oom", "summary": "x"})
    ui.tool("run_canary", {"contract_id": "fc_x1"})
    text = console.export_text()
    assert "› plan fixes for inc-1" in text and "› record incident shop/checkout (oom)" in text
    assert text.count("▲") == 1 and "▲ run canary fc_x1" in text


def test_parallel_reads_are_shown_as_pairs_each_call_with_its_own_result():
    ui, console = ui_and_console()
    ui.tool("k8s_get", {"kind": "pods", "namespace": "shop"}, "c1")
    ui.tool("k8s_events", {"namespace": "shop"}, "c2")
    assert console.export_text(clear=False) == ""  # nothing yet: a call is printed with what it found
    assert ui.activity() == "kubectl get pods -n shop (+1 more)"
    ui.result("k8s_events", "no events", "c2")
    assert ui.activity() == "kubectl get pods -n shop"
    ui.result("k8s_get", "checkout-1  0/1  CrashLoopBackOff  restarts=12", "c1")
    lines = [ln.strip() for ln in console.export_text().splitlines() if ln.strip()]
    assert lines == ["› kubectl get events -n shop", "└ no events",
                     "› kubectl get pods -n shop", "└ checkout-1 0/1 CrashLoopBackOff restarts=12"]
    assert ui.activity() == "thinking"


def test_a_failed_read_says_what_is_wrong_once_not_three_times():
    ui, console = ui_and_console()
    problem = ("ERROR: No kubeconfig found, so no cluster is connected. Connect kubectl to your cluster first, "
               "then check with `kubectl get nodes`.")
    for i, kind in enumerate(("pods", "deployments", "events")):
        ui.tool("k8s_get", {"kind": kind, "namespace": "shop"}, f"c{i}")
    for i in range(3):
        ui.result("k8s_get", problem, f"c{i}")
    text = console.export_text()
    assert text.count("No kubeconfig found, so no cluster is connected.") == 1
    assert "ERROR:" not in text and "ConfigException" not in text
    assert text.count("✗") == 3 and text.count("same problem") == 2


def test_the_banner_shows_what_this_session_is_connected_to():
    from sniffdog.doctor import Check

    console = make_console(record=True, width=100, force_terminal=False, color_system=None)
    ui = ChatUI(console, thread="s-test", handle="alice", mode="local", model="anthropic:test", checks=[
        Check("cluster", True, "staging · Kubernetes v1.31.2"),
        Check("metrics", False, "No Prometheus found in the cluster.", "Install one, or set SNIFFDOG_PROMETHEUS_URL."),
    ])
    ui.banner()
    text = console.export_text()
    assert "✓ cluster" in text and "staging · Kubernetes v1.31.2" in text
    assert "✗ metrics" in text and "No Prometheus found in the cluster." in text
    assert "Install one, or set SNIFFDOG_PROMETHEUS_URL." in text


def test_a_whole_turn_reads_like_a_transcript(backend):  # noqa: F811
    ui, console = ui_and_console()

    def decide(messages):
        done = tool_results(messages)
        if "k8s_logs" not in done:
            return call("k8s_logs", pod="checkout-1", namespace="shop")
        from langchain_core.messages import AIMessage
        return AIMessage(content="It is **OOMKilled**. I would raise the memory limit.")

    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver())

    async def go():
        async def approve(req):
            return {"type": "reject", "message": "no"}
        with ui.thinking():
            await turn(agent, "t1", "checkout keeps restarting", approve=approve, on_message=ui.message,
                       on_tool=ui.tool, on_result=ui.result)

    asyncio.run(go())
    text = console.export_text()
    assert text.index("kubectl logs") < text.index("It is OOMKilled")  # evidence first, then the answer
    assert "kubectl logs checkout-1 -n shop" in text and "It is OOMKilled" in text
    assert "hunter2" not in text  # the agent's sanitized view is what the screen shows too


def test_banner_and_help_list_the_commands():
    ui, console = ui_and_console()
    ui.banner()
    ui.help()
    text = console.export_text()
    assert "sniffdog" in text and "@alice" in text and "session s-test" in text
    assert "/fixes" in text and "/exit" in text and "changes always ask" in text


def test_the_chat_loop_handles_slash_commands_and_exits_cleanly(tmp_path, monkeypatch):
    """`sniffdog chat` with piped input (no TTY): banner, /help, /fixes, an unknown command, /exit."""
    from typer.testing import CliRunner

    import sniffdog.agent as agent
    import sniffdog.backends as b
    from backend.harness import FixMemory
    from sniffdog.cli import app

    from .harness_helpers import contract, prediction

    db = tmp_path / "mem.sqlite3"
    monkeypatch.setenv("SNIFFDOG_MEMORY_DB", str(db))
    monkeypatch.setenv("SNIFFDOG_CHECKPOINT_DB", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("SNIFFDOG_USER", "alice")
    monkeypatch.setenv("SNIFFDOG_HARNESS_EXECUTOR", "none")
    monkeypatch.delenv("SNIFFDOG_SERVER_URL", raising=False)
    monkeypatch.delenv("SNIFFDOG_TOKEN", raising=False)
    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setattr(b, "CREDENTIALS", tmp_path / "home" / "credentials.json")
    monkeypatch.setattr(agent, "HOME", tmp_path / "home")
    from sniffdog import llm

    monkeypatch.setattr(llm, "HOME", tmp_path / "home")  # never the developer's own models or keychain
    monkeypatch.setattr(llm, "_system_keyring", lambda: None)
    monkeypatch.setenv("SNIFFDOG_AGENT_MODEL", "ollama:test")  # a local model: no key needed
    from types import SimpleNamespace

    monkeypatch.setattr(agent, "model_chain", lambda spec=None: SimpleNamespace(
        primary=object(), primary_spec="groq:x", fallbacks=[], skipped=[], specs=["groq:x"]))
    monkeypatch.setattr(agent, "build_agent", lambda *a, **k: object())
    mem = FixMemory(db)
    c = contract(cid="fc_chat01", incident="inc-chat")
    mem.record_incident(prediction(pid=c.incident_id))
    mem.add_proposed(c)
    mem.close()

    r = CliRunner().invoke(app, ["chat"], input="/help\n/fixes\n/nope\n/exit\n")
    assert r.exit_code == 0, r.output
    assert "fixes that prove they work" in r.output and "@alice" in r.output
    assert "/fixes" in r.output and "fc_chat01" in r.output
    assert "unknown command /nope" in r.output and "resume with: sniffdog chat --resume" in r.output


def test_canary_phases_print_live_in_the_chat():
    import io

    from rich.console import Console

    from sniffdog.ui import ChatUI, make_console

    buf = io.StringIO()
    ui = ChatUI(make_console(file=buf) if "file" in make_console.__code__.co_varnames else Console(file=buf, width=100),
                thread="s-1", handle="a", mode="local", model="m")
    ui.canary_event({"type": "canary_started", "content": "checkout-sdt1 vs checkout-sdb1"})
    ui.canary_event({"type": "canary_verdict", "content": "confirmed: treatment 56% vs control 86%"})
    ui.canary_event({"type": "not_a_phase", "content": "ignored"})
    out = buf.getvalue()
    assert "canary arms created" in out and "judged" in out and "ignored" not in out


def test_a_describe_result_is_summarized_by_its_first_finding():
    from sniffdog.ui import summarize_result

    text = "FINDINGS:\n- container app was OOMKilled (exit 137) and has restarted 4 times\n- x\n\nDETAIL:\n{\n}"
    assert summarize_result("k8s_describe", text) == "container app was OOMKilled (exit 137) and has restarted 4 times (+1 more findings)"


def test_a_provider_switch_is_announced_in_the_chat():
    import io

    from rich.console import Console

    from sniffdog.ui import ChatUI

    buf = io.StringIO()
    ui = ChatUI(Console(file=buf, width=120), thread="s-1", handle="a", mode="local", model="anthropic:claude-haiku-5-5")
    ui.switched("anthropic:claude-haiku-5-5", "groq:openai/gpt-oss-120b", "no credit")
    out = buf.getvalue()
    assert "anthropic:claude-haiku-5-5" in out and "no credit" in out and "groq:openai/gpt-oss-120b" in out
    assert ui.model == "groq:openai/gpt-oss-120b"  # the banner/toolbar now name the model actually answering


def test_each_answer_shows_what_it_cost_and_the_session_total():
    import io

    from sniffdog.cost import CostMeter
    from sniffdog.ui import ChatUI, make_console

    buf = io.StringIO()
    meter = CostMeter()
    ui = ChatUI(make_console(file=buf, width=120), thread="s-1", handle="a", mode="local", model="m", meter=meter)
    ui.turn_started()
    meter.add("claude-haiku-5-5", {"input_tokens": 40_000, "output_tokens": 1_200})
    ui.turn_finished()
    assert "41.2k tokens · $0.0046" in buf.getvalue()
    assert "$0.0046" in ui.toolbar()


def test_the_first_run_connects_a_model_and_then_opens_the_chat(tmp_path, monkeypatch):
    """`sniffdog` on a new machine: no error to read and no second command to type. Paste a key, start asking."""
    from types import SimpleNamespace

    from typer.testing import CliRunner

    import sniffdog.agent as agent
    import sniffdog.backends as b
    import sniffdog.cli as cli
    from sniffdog import llm

    from .test_llm import MemoryKeyring

    ring = MemoryKeyring()
    monkeypatch.setattr(llm, "HOME", tmp_path / "home")
    monkeypatch.setattr(llm, "_system_keyring", lambda: ring)
    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setattr(b, "CREDENTIALS", tmp_path / "home" / "credentials.json")
    monkeypatch.setattr(agent, "HOME", tmp_path / "home")
    monkeypatch.setenv("SNIFFDOG_MEMORY_DB", str(tmp_path / "mem.sqlite3"))
    monkeypatch.setenv("SNIFFDOG_CHECKPOINT_DB", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("SNIFFDOG_HARNESS_EXECUTOR", "none")
    for name in ("SNIFFDOG_AGENT_MODEL", "SNIFFDOG_SERVER_URL", "SNIFFDOG_TOKEN", *(p.env for p in llm.PROVIDERS.values())):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(llm, "check_key", lambda provider, key, model=None: llm.KeyCheck(True, "ok", "answered", 7))
    monkeypatch.setattr(llm, "build_model", lambda spec, keys=None: object())
    monkeypatch.setattr(agent, "build_agent", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(cli, "_can_prompt", lambda: True)  # a person is at the keyboard

    r = CliRunner().invoke(cli.app, [], input="sk-ant-first\n/exit\n")
    assert r.exit_code == 0, r.output
    assert "no model configured" not in r.output
    assert "key works" in r.output and "fixes that prove they work" in r.output  # set up, then the chat banner
    assert llm.LLMConfig.load().chain == ["anthropic:claude-haiku-5-5"]


def test_without_a_person_at_the_keyboard_a_missing_model_is_an_error_that_says_what_to_run(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import sniffdog.backends as b
    import sniffdog.cli as cli
    from sniffdog import llm

    monkeypatch.setattr(llm, "HOME", tmp_path / "home")
    monkeypatch.setattr(llm, "_system_keyring", lambda: None)
    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    for name in ("SNIFFDOG_AGENT_MODEL", *(p.env for p in llm.PROVIDERS.values())):
        monkeypatch.delenv(name, raising=False)
    r = CliRunner().invoke(cli.app, [], input="")
    assert r.exit_code == 1 and "sniffdog setup" in r.output and "Traceback" not in r.output


def test_the_answer_shows_under_the_spinner_while_it_is_written():
    ui, console = ui_and_console()
    assert ui.activity() == "thinking" and ui.preview() == []
    ui.token("It is ")
    ui.token("OOMKilled.\nRaise the limit.")
    assert ui.activity() == "writing"
    assert ui.preview() == ["It is OOMKilled.", "Raise the limit."]
    ui.token(" word" * 400)
    assert len(ui.preview()) == 8 and all(len(line) <= console.width for line in ui.preview())  # a window, not a wall
    ui.message("It is OOMKilled.")
    assert ui.preview() == [] and ui.activity() == "thinking"  # the rendered message replaces the preview
    assert "It is OOMKilled." in console.export_text()


def test_a_read_in_flight_takes_the_spinner_over_from_the_preview():
    ui, _ = ui_and_console()
    ui.token("Checking the pods first.")
    ui.tool("k8s_get", {"kind": "pods", "namespace": "shop"}, "c1")
    assert ui.activity() == "kubectl get pods -n shop"


def test_the_line_that_is_always_on_screen_names_the_cluster():
    from sniffdog.doctor import Check

    def ui_with(check):
        console = make_console(record=True, width=100, force_terminal=False, color_system=None)
        return ChatUI(console, thread="s", handle="alice", mode="local", checks=[check])

    connected = ui_with(Check("cluster", True, "staging · Kubernetes v1.31.2")).toolbar()
    assert "staging" in connected and "Kubernetes" not in connected and "0 tool calls" in connected
    assert "no cluster" in ui_with(Check("cluster", False, "No kubeconfig found.", "Connect kubectl.")).toolbar()
    assert "cluster" not in ui_and_console()[0].toolbar()  # nothing is claimed when nothing was checked


def test_doctor_is_a_command_inside_the_chat():
    from sniffdog.ui import SLASH_COMMANDS

    assert "/doctor" in SLASH_COMMANDS
