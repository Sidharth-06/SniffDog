"""Smoke-test an installed Sniffdog the way a user's machine runs it. Standard library only.

    python release/smoke.py            # uses `sniffdog` and `sniffdog-guard` from PATH

Checks: the version prints; the guard redirects a kubectl change and passes a read; the MCP server
answers the handshake and lists its tools; the installed package is compiled (no .py next to it).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time


def run(cmd: list[str], stdin: str = "", timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)


def mcp_tools(exe: str, msgs: list[dict], timeout: float = 60) -> tuple[list[str], str]:
    """Talk to the MCP server the way a client does: keep the connection open until the tool list has arrived."""
    import threading

    p = subprocess.Popen([exe, "mcp", "--agent", "smoke"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8")
    tools: list[str] = []
    got = threading.Event()

    def read() -> None:
        for line in p.stdout:
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if reply.get("id") == 2:
                tools.extend(x["name"] for x in (reply.get("result") or {}).get("tools", []))
                got.set()

    threading.Thread(target=read, daemon=True).start()
    try:
        for msg in msgs:
            p.stdin.write(json.dumps(msg) + "\n")
            p.stdin.flush()
        got.wait(timeout)
        p.stdin.close()
        p.wait(timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        p.kill()
    return tools, (p.stderr.read() if p.stderr else "")


def main() -> int:
    failures: list[str] = []

    def check(ok: bool, what: str, detail: str = "") -> None:
        print(("ok    " if ok else "FAIL  ") + what + (f": {detail}" if detail and not ok else ""), flush=True)
        if not ok:
            failures.append(what)

    exe, guard = shutil.which("sniffdog"), shutil.which("sniffdog-guard")
    check(bool(exe), "sniffdog is on PATH")
    check(bool(guard), "sniffdog-guard is on PATH")
    if failures:
        return 1

    v = run([exe, "--version"])
    check(v.returncode == 0 and v.stdout.startswith("sniffdog "), "sniffdog --version", v.stdout + v.stderr)

    event = {"tool_name": "Bash", "tool_input": {"command": "kubectl -n shop set image deploy/checkout app=img:2"}}
    t = time.perf_counter()
    g = run([guard], json.dumps(event))
    took = time.perf_counter() - t
    try:
        decision = json.loads(g.stdout)["hookSpecificOutput"]["permissionDecision"]
    except (ValueError, KeyError):
        decision = None
    check(decision == "deny", "guard redirects a kubectl change", g.stdout + g.stderr)
    check(took < 3, f"guard answers quickly ({took:.2f}s)")
    read = run([guard], json.dumps({"tool_name": "Bash", "tool_input": {"command": "kubectl get pods"}}))
    check(read.returncode == 0 and read.stdout == "", "guard passes a read", read.stdout + read.stderr)

    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    tools, mcp_err = mcp_tools(exe, msgs)
    check({"submit_fix", "get_verdict", "scorecard"} <= set(tools), "MCP server lists its tools", mcp_err[-500:])

    d = run([exe, "doctor", "--quick", "--json"])  # never a traceback, whatever this machine is connected to
    try:
        names = {c["name"] for c in json.loads(d.stdout)}
    except ValueError:
        names = set()
    check({"model", "cluster"} <= names and d.returncode in (0, 1), "sniffdog doctor reports", d.stdout[-300:] + d.stderr[-300:])

    probe = ("import sniffdog, backend.harness, sniffdog.guard, os;"
             "print(type(sniffdog.__loader__).__name__, os.path.exists(os.path.join(os.path.dirname(sniffdog.__file__), 'cli.py')))")
    # -I and a neutral folder: from a checkout, the source tree in the current folder would be imported instead
    py = (subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, timeout=60,
                         cwd=tempfile.gettempdir()) if "--in-env" in sys.argv else None)
    if py is not None:
        check(py.returncode == 0 and "True" not in py.stdout, "installed package is compiled, no source beside it",
              py.stdout + py.stderr)

    print("all checks passed" if not failures else f"{len(failures)} check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
