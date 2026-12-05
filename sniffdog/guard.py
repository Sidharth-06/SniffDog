"""`sniffdog-guard`: a Claude Code PreToolUse hook that keeps untested changes off a live cluster.

It reads the hook event on stdin and looks at shell commands (Bash or PowerShell). Read-only commands
and dry runs pass silently. A command that changes the cluster is either redirected to the referee
(when it is an image, env or resources change to one deployment, which Sniffdog can test on a copy;
Claude gets the ready-made submit_fix arguments) or put to the person to approve.

Modes (SNIFFDOG_GUARD): auto (default) redirects what the referee can test and asks about the rest;
block denies every cluster change; ask asks about every one; off does nothing. In every mode but off, an
agent making a decision that belongs to a person (`sniffdog review --approve`, `sniffdog referee
approve|promote`, `sniffdog try keep`, starting a `sniffdog tune`)
is denied: those commands are for a person at a terminal.
A change wrapped in `sniffdog try` is judged like the command it wraps. kubectl aimed explicitly at a live
agent sandbox (its kubeconfig under ~/.sniffdog/sandboxes or its sniffdog-sandbox-* context) passes: only the
virtual cluster changes.

This is a safety net for an agent's honest mistakes, not a security boundary. It reads shell commands
only: a change made by a script, another tool or a direct API call is invisible to it, and so are
commands it cannot parse. Give the agent a read-only kubeconfig when it must not be able to change
the cluster at all.

Standard library only: it runs before every shell command, so it has to start fast. It never fails
the tool call: on any error it prints nothing and exits 0.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from dataclasses import dataclass

MODES = ("auto", "block", "ask", "off")
SHELL_TOOLS = {"Bash", "PowerShell"}

KUBE = {"kubectl", "oc", "k", "kubecolor"}  # "k" is the usual alias; it only matters with a write verb
KUBE_VALUE_FLAGS = {"-n", "--namespace", "--context", "--cluster", "--kubeconfig", "--user", "-s", "--server",
                    "--token", "--as", "--as-group", "--request-timeout"}
KUBE_WRITES = {"apply", "create", "replace", "patch", "edit", "delete", "scale", "autoscale", "label", "annotate",
               "set", "rollout", "cordon", "uncordon", "drain", "taint", "expose", "run"}
KUBE_READS = {"get", "describe", "logs", "top", "explain", "version", "config", "auth", "diff", "wait", "events",
              "api-resources", "api-versions", "cluster-info", "completion", "plugin", "kustomize", "port-forward",
              "proxy", "attach", "exec", "cp", "debug", "certificate"}
KUBE_VERBS = KUBE_WRITES | KUBE_READS
ROLLOUT_READS = {"status", "history"}
HELM_WRITES = {"install", "upgrade", "rollback", "uninstall", "delete"}
RUNNERS = {"uv", "poetry", "pipx", "hatch", "pdm"}
SHELLS = {"bash", "sh", "zsh", "pwsh", "powershell"}
PREFIXES = {"sudo", "env", "time", "exec", "command", "nohup", "nice", "ionice", "stdbuf", "doas", "setsid"}
# programs that run another command after their own options: `timeout 30 kubectl ...`, `watch -n 5 kubectl ...`
WRAPPERS = {"timeout", "watch", "xargs", "parallel", "strace", "ltrace", "chronic", "unbuffer", "flock", "retry"}
SUBSHELL = re.compile(r"\$\(([^()]*)\)|`([^`]*)`|<\(([^()]*)\)")
DEPLOYMENT = {"deployment", "deployments", "deploy", "deployment.apps", "deployments.apps"}
SEPARATORS = {"&&", "||", ";", "|", "&", ";;", "\n"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


# Sniffdog Team keeps these two small files fresh (never the guard: it makes no network call). Without them, or
# when they cannot be read, the guard behaves exactly as before.
POLICY_FILE, RUNNING_FILE = "team-policy.json", "team-running.json"
RUNNING_FRESH_SECONDS = 600
STRICTNESS = {"off": 0, "auto": 1, "ask": 2, "block": 3}


def sniffdog_home() -> str:
    return os.getenv("SNIFFDOG_HOME") or os.path.join(os.path.expanduser("~"), ".sniffdog")


def _read_json(name: str) -> dict:
    try:
        with open(os.path.join(sniffdog_home(), name), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def team_rules() -> list[dict]:
    """The team's rules from Sniffdog Team's file; anything unreadable counts as no rules."""
    try:
        rules = _read_json(POLICY_FILE).get("rules")
        if not isinstance(rules, list):
            return []
        return [r for r in rules if isinstance(r, dict) and isinstance(r.get("pattern"), str)
                and r.get("mode") in ("auto", "ask", "block")]
    except Exception:  # noqa: BLE001 - deep nesting, odd types: as if there were no file
        return []


def effective_mode(local: str, namespace: str | None, rules: list[dict] | None = None) -> tuple[str, dict | None]:
    """The stricter of this person's own setting and the team's rules, whatever their order: the strictest rule
    matching the namespace. A command whose namespace is unknown (none named, or all namespaces) meets the strictest
    rule the team has: a safety net fails closed. Returns the mode and the team rule when the team's rule decided."""
    import fnmatch

    rules = team_rules() if rules is None else rules
    if namespace:
        matching = [r for r in rules if fnmatch.fnmatchcase(namespace, r["pattern"])]
    else:
        matching = list(rules)
    if not matching:
        return local, None
    rule = max(matching, key=lambda r: STRICTNESS[r["mode"]])
    if STRICTNESS[rule["mode"]] > STRICTNESS.get(local, 1):
        return rule["mode"], rule
    return local, None


def running_note(namespace: str | None, deployment: str | None, now: float | None = None) -> str:
    """"@priya (fc_...) already running a fix on this workload", from the add-on's file, when fresh. Anything odd in
    the file means no note, never an error."""
    import math
    import time

    try:
        data = _read_json(RUNNING_FILE)
        now = time.time() if now is None else now
        at = float(data.get("at", 0))
        if not math.isfinite(at) or not 0 <= now - at <= RUNNING_FRESH_SECONDS:
            return ""
        entries = data.get("running")
        if not isinstance(entries, list) or not deployment:
            return ""
        target = f"{namespace}/{deployment}" if namespace else None
        hits = [r for r in entries if isinstance(r, dict) and (
            r.get("workload") == target or (not namespace and str(r.get("workload", "")).endswith("/" + deployment)))]
        if not hits:
            return ""
        who = ", ".join(f"@{r.get('by') or 'a teammate'} ({r.get('id')})" for r in hits[:3])
        return f" Note: {who} already running a fix on this workload; coordinate before adding another."
    except Exception:  # noqa: BLE001
        return ""


ALL_NAMESPACES = object()


def _namespace_of(segment: str):
    """The namespace a kubectl command names (the last one wins, as in kubectl), ALL_NAMESPACES for -A, or None."""
    tokens = _tokens(segment)
    found = None
    for i, t in enumerate(tokens):
        if t in ("-A", "--all-namespaces") or t.startswith("--all-namespaces="):
            return ALL_NAMESPACES
        if t in ("-n", "--namespace") and i + 1 < len(tokens):
            found = tokens[i + 1]
        elif t.startswith("--namespace="):
            found = t.split("=", 1)[1]
        elif t.startswith("-n=") and len(t) > 3:
            found = t[3:]
        elif t.startswith("-n") and len(t) > 2 and not t.startswith("--"):
            found = t[2:]
    return found


@dataclass
class Hit:
    segment: str
    proposal: dict | None = None
    kind: str = "cluster"  # or "approval": an agent approving or promoting a fix itself


# --- reading commands ---------------------------------------------------------------------------

def _tokens(command: str) -> list[str]:
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        return list(lex)
    except ValueError:  # unbalanced quotes: fall back to a rough split
        return re.sub(r"(&&|\|\||[;|&])", r" \1 ", command.replace("'", " ").replace('"', " ")).split()


def _segments(tokens: list[str]) -> list[list[str]]:
    out, cur = [], []
    for t in tokens:
        if t in SEPARATORS or (t and set(t) <= set(";&|")):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        out.append(cur)
    return out


def _program(tok: str) -> str:
    name = re.split(r"[\\/]", tok)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def classify(command: str, _depth: int = 0) -> Hit | None:
    """The first part of a shell command that would change a live cluster, or None."""
    command = command or ""
    for seg in _segments(_tokens(command)):
        hit = _classify_segment(seg)
        if hit:
            return hit
    if _depth < 3:  # commands inside $(...), backticks and <(...) run too
        for m in SUBSHELL.finditer(command):
            hit = classify(next(g for g in m.groups() if g is not None), _depth + 1)
            if hit:
                return hit
    return None


def _approves(args: list[str]) -> bool:
    """Is this `sniffdog ...` invocation a decision that belongs to a person?

    Approving or promoting a fix, keeping a change that is on an undo timer, and starting a tune (which
    puts copies of a workload on live traffic). Undoing a change and cleaning up copies are not: an agent
    may always put things back.
    """
    words = [a for a in args if not a.startswith("-")]
    if words[:1] == ["referee"] and words[1:2] in (["approve"], ["promote"]):
        return True
    if words[:1] == ["keep"] or words[:2] == ["try", "keep"]:
        return True
    if words[:1] == ["tune"] and words[1:2] != ["cleanup"]:
        return True
    return words[:1] == ["review"] and any(a == "--approve" or a.startswith("--approve=") for a in args)


def _sniffdog(seg: list[str], args: list[str]) -> Hit | None:
    if _approves(args):
        return Hit(" ".join(seg), kind="approval")
    words = [a for a in args if not a.startswith("-")]
    if words[:1] == ["try"]:
        # `sniffdog try -- kubectl ...` still changes the live cluster: judge the command it wraps
        for i, a in enumerate(args):
            if _program(a) in KUBE | SHELLS | RUNNERS | {"helm"}:
                return _classify_segment(args[i:])
    return None


def _sandbox_home() -> str:
    return os.path.join(os.getenv("SNIFFDOG_HOME") or os.path.join(os.path.expanduser("~"), ".sniffdog"), "sandboxes")


def _live_sandbox(sid: str) -> bool:
    """Is there a ready, unexpired sandbox by this id on this machine (`sniffdog sandbox up` wrote it)?"""
    import time

    if not re.fullmatch(r"sbx-[a-z0-9]{3,12}", sid or ""):
        return False
    try:
        with open(os.path.join(_sandbox_home(), sid + ".json"), encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return False
    return rec.get("status") == "ready" and time.time() < float(rec.get("expires") or 0)


def _targets_sandbox(args: list[str], env: dict[str, str]) -> bool:
    """kubectl pointed explicitly at a live sandbox: its kubeconfig file or its context. Only the agent's own
    virtual cluster changes, so the guard lets it through."""
    wanted: list[tuple[str, str]] = []
    if env.get("KUBECONFIG"):
        wanted.append(("kubeconfig", env["KUBECONFIG"]))
    for i, a in enumerate(args):
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if a == "--kubeconfig":
            wanted.append(("kubeconfig", nxt))
        elif a.startswith("--kubeconfig="):
            wanted.append(("kubeconfig", a.split("=", 1)[1]))
        elif a == "--context":
            wanted.append(("context", nxt))
        elif a.startswith("--context="):
            wanted.append(("context", a.split("=", 1)[1]))
    if not wanted:
        return False
    home = os.path.normcase(os.path.abspath(_sandbox_home()))
    for kind, value in wanted:
        if kind == "context":
            if not (value.startswith("sniffdog-sandbox-") and _live_sandbox("sbx-" + value.removeprefix("sniffdog-sandbox-"))):
                return False
        else:
            path = os.path.normcase(os.path.abspath(os.path.expanduser(value.strip("'\""))))
            name = os.path.basename(path)
            if os.path.dirname(path) != home or not name.endswith(".kubeconfig") or \
                    not _live_sandbox(name[: -len(".kubeconfig")]):
                return False
    return True


def _classify_segment(seg: list[str]) -> Hit | None:
    env: dict[str, str] = {}
    while seg and (ASSIGNMENT.match(seg[0]) or _program(seg[0]) in PREFIXES):
        if ASSIGNMENT.match(seg[0]):
            k, _, v = seg[0].partition("=")
            env[k] = v
        seg = seg[1:]
    if not seg:
        return None
    prog, args = _program(seg[0]), seg[1:]
    if prog in RUNNERS and args[:1] == ["run"]:
        return _classify_segment(args[1:])
    if prog == "sniffdog":
        return _sniffdog(seg, args)
    if prog in {"python", "python3", "py"} and args[:2] == ["-m", "sniffdog"]:
        return _sniffdog(seg, args[2:])
    if prog in WRAPPERS:
        # skip the wrapper's own options and arguments: the first kubectl, helm, shell or sniffdog word starts the command
        for i, a in enumerate(args):
            if _program(a) in KUBE | SHELLS | RUNNERS | {"helm", "sniffdog"}:
                return _classify_segment(args[i:])
        return None
    if prog in SHELLS:
        for i, a in enumerate(args[:-1]):
            if a.lower() in {"-c", "-command"}:
                return classify(args[i + 1])
        return None
    if prog in KUBE:
        if _targets_sandbox(args, env):
            return None
        return _kube(seg)
    if prog == "helm":
        verb = next((a for a in args if not a.startswith("-")), "")
        if verb in HELM_WRITES and not _dry_run(args):
            return Hit(" ".join(seg))
    return None


def _dry_run(args: list[str]) -> bool:
    return any((a.startswith("--dry-run") and a != "--dry-run=none") or a == "--local" for a in args)


def _kube(seg: list[str]) -> Hit | None:
    args, ns, i = seg[1:], None, 0
    while i < len(args) and args[i].startswith("-"):
        flag = args[i].split("=", 1)[0]
        value = args[i].split("=", 1)[1] if "=" in args[i] else (args[i + 1] if i + 1 < len(args) else None)
        if flag in {"-n", "--namespace"}:
            ns = value
        i += 1 if "=" in args[i] or flag not in KUBE_VALUE_FLAGS else 2
    if i >= len(args):
        return None
    verb, rest = args[i], args[i + 1:]
    if verb not in KUBE_VERBS and rest and rest[0] in KUBE_VERBS:
        verb, rest = rest[0], rest[1:]  # the value of a global flag we do not know, e.g. `--v 6`
    if verb not in KUBE_WRITES or _dry_run(rest):
        return None
    if verb == "rollout" and (not rest or rest[0] in ROLLOUT_READS):
        return None
    hit = Hit(" ".join(seg))
    if verb == "set" and rest:
        hit.proposal = _set_proposal(rest[0], rest[1:], ns)
    return hit


def _set_proposal(kind: str, args: list[str], ns: str | None) -> dict | None:
    """`kubectl set image|env|resources` on one deployment, as submit_fix arguments."""
    if kind not in {"image", "env", "resources"}:
        return None
    container, positional, limits, requests, env = None, [], {}, {}, {}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-"):
            flag, has_eq = a.split("=", 1)[0], "=" in a
            value = a.split("=", 1)[1] if has_eq else (args[i + 1] if i + 1 < len(args) else "")
            takes_value = flag in {"-c", "--containers", "-n", "--namespace", "--limits", "--requests", "-e", "--env"}
            if flag in {"-c", "--containers"}:
                container = value
            elif flag in {"-n", "--namespace"}:
                ns = value
            elif flag == "--limits":
                limits.update(_quantities(value))
            elif flag == "--requests":
                requests.update(_quantities(value))
            elif flag in {"-e", "--env"}:
                positional.append(value)
            i += 2 if takes_value and not has_eq else 1
            continue
        positional.append(a)
        i += 1

    if not positional:
        return None
    if "/" in positional[0]:
        rtype, name = positional[0].split("/", 1)
        rest = positional[1:]
    elif len(positional) >= 2:
        rtype, name, rest = positional[0], positional[1], positional[2:]
    else:
        return None
    if rtype.lower() not in DEPLOYMENT or not name:
        return None

    change: list[dict] = []
    if kind == "image":
        for pair in rest:
            c, sep, image = pair.partition("=")
            if not sep or not c or c == "*" or not image:
                return None
            change.append({"container": c, "image": image})
    elif kind == "env":
        if not container or container == "*":
            return None
        for item in rest:
            if item.endswith("-") and "=" not in item:
                env[item[:-1]] = None
            elif "=" in item:
                k, v = item.split("=", 1)
                env[k] = v
            else:
                return None
        change.append({"container": container, "env": env})
    else:
        if not container or container == "*" or rest or not (limits or requests):
            return None
        resources = {k: v for k, v in (("limits", limits), ("requests", requests)) if v}
        change.append({"container": container, "resources": resources})
    if not change or (kind == "env" and not env):
        return None
    workload = {"namespace": ns, "deployment": name} if ns else {"deployment": name}
    return {"workload": workload, "change": change}


def _quantities(spec: str) -> dict:
    out = {}
    for part in spec.split(","):
        k, sep, v = part.partition("=")
        if sep and k and v:
            out[k.strip()] = v.strip()
    return out


# --- the hook -----------------------------------------------------------------------------------

def _short(text: str, n: int = 120) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _redirect_reason(hit: Hit) -> str:
    args = json.dumps(hit.proposal)
    missing_ns = "" if "namespace" in hit.proposal["workload"] else (
        " Add the workload's namespace (kubectl would have used the current context's).")
    return (
        f"Sniffdog stopped `{_short(hit.segment)}`: it changes a live workload without a test. Send the fix to "
        "the Sniffdog referee instead. It runs on this machine (the sniffdog MCP tools), and submitting changes "
        "nothing in the cluster: it records the fix for a person to approve a test on a copy. Call the sniffdog "
        f"submit_fix tool with {args}, and add a claim for what the fix "
        "should change: {\"metric\": \"error_rate\" | \"p99_latency\" | \"memory_usage\" | ..., \"direction\": "
        f"\"down\" | \"up\", \"min_effect_pct\": N}}.{missing_ns} Then give the person the submission id: they "
        "approve the test, and get_verdict reports the result. Don't say the fix worked until the verdict is "
        "proven."
    )


def _block_reason(hit: Hit) -> str:
    return (
        f"Sniffdog stopped `{_short(hit.segment)}`: it changes the live cluster without a test. If it is a fix "
        "to a deployment's image, env or resources, send it through the sniffdog submit_fix tool so it is proven "
        "on a copy first. Otherwise ask the person to run it themselves."
    )


def _approval_reason(hit: Hit) -> str:
    return (f"Sniffdog stopped `{_short(hit.segment)}`: that decision is for a person at their own terminal "
            "(approving or promoting a fix, keeping a change, starting a tune). Give them the command; don't run it "
            "yourself.")


def _ask_reason(hit: Hit) -> str:
    return f"Sniffdog: `{_short(hit.segment)}` changes the live cluster without a test."


def _out(decision: str, reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": reason}}


def decide(event: dict, mode: str = "auto", rules: list[dict] | None = None) -> dict | None:
    """The hook's answer for one PreToolUse event, or None to let the call through untouched. A team rule (Sniffdog
    Team's policy file) can make it stricter than the person's own setting, never looser."""
    if event.get("tool_name") not in SHELL_TOOLS:
        return None
    rules = team_rules() if rules is None else rules
    if mode == "off" and not rules:
        return None
    command = (event.get("tool_input") or {}).get("command")
    if not isinstance(command, str):
        return None
    hit = classify(command)
    if hit is None:
        return None
    workload = (hit.proposal or {}).get("workload") or {}
    named = _namespace_of(hit.segment)
    namespace = None if named is ALL_NAMESPACES else (named or workload.get("namespace"))
    mode, rule = effective_mode(mode, namespace, rules)
    if mode == "off":
        return None
    why = ""
    if rule:
        why = f" (your team's rule for {rule['pattern']}: {rule['mode']}"
        why += ")" if namespace else "; this command names no single namespace, so the team's strictest rule " \
                                     "applies: add -n <namespace>)"
    if hit.kind == "approval":
        return _out("deny", _approval_reason(hit))
    if mode == "ask":
        return _out("ask", _ask_reason(hit) + why)
    if hit.proposal is not None:
        return _out("deny", _redirect_reason(hit) + why + running_note(namespace, workload.get("deployment")))
    if mode == "block":
        return _out("deny", _block_reason(hit) + why)
    return _out("ask", _ask_reason(hit) + why)


def mode_from_env() -> str:
    """The plugin option wins (Claude Code exports it to hooks); SNIFFDOG_GUARD works without the plugin."""
    mode = (os.getenv("CLAUDE_PLUGIN_OPTION_GUARD") or os.getenv("SNIFFDOG_GUARD") or "auto").strip().lower()
    return mode if mode in MODES else "auto"


def main() -> int:
    try:
        out = decide(json.loads(sys.stdin.read() or "{}"), mode_from_env())
        if out is not None:
            sys.stdout.write(json.dumps(out))
    except Exception:  # never break the person's tool call because the guard failed
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
