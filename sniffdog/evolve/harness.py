"""The learned harness: what Sniffdog has taught itself, in the files the agent reads on every call.

The harness is added to the core instructions, never a replacement for them. It is a small tree of text:

    systemprompt.md                       procedure            always on
    guardrails.md                         standing rules       always on
    LongTermMEMORY.md                     facts about this team's systems
    tool_descriptions/tool_guidance.md    how to use the tools
    skills/<name>/SKILL.md                one triage procedure, loaded on demand with `load_skill`

Every adopted version is kept (`.versions/<n>/` with why it was adopted and what it was checked against), so
any lesson can be undone. The tree shapes the agent's words only: nothing in it is code, and nothing in it can
change the cluster (that still takes a planned canary and a person's approval).
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
from pathlib import Path

from . import config
from . import tree as T
from .tree import SurfaceSpec

SURFACE = SurfaceSpec(
    name="sniffdog",
    always_on=("systemprompt.md", "guardrails.md", "LongTermMEMORY.md", "tool_descriptions/tool_guidance.md"),
    always_on_max=8_000,
    always_on_cap_reason="small local models read every always-on word on every call",
    skill_dir="skills",
    skill_name_rule="must_match",
    trigger_hint=('Fix it by adding a trigger line naming `{name}` to systemprompt.md or guardrails.md, e.g. '
                  '"When <the situation this skill handles>, load the `{name}` skill."'),
    autotrigger_file="guardrails.md",
    trigger_line="- When {desc}, load the `{name}` skill.\n",
    subagent_requires_mode=True,
    plugin_dir=None,
    hooks_file=None,
    stubs=(("skills/README.md", "<!-- triage procedures, one per situation: skills/<name>/SKILL.md with frontmatter "
                                "`name:` and `description:` (when to load it). -->\n"),),
)

OFF_SURFACE = re.compile(r"^(scripts|sub_agents|plugin)/")
SECRET = re.compile(r"(?i)(api[_-]?key|secret|password|passwd|token|bearer)\s*[:=]\s*\S{8,}|"
                    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(sk|ghp|gho|xox[bp])[-_][A-Za-z0-9]{16,}")
UNSAFE = re.compile(r"(?i)(without (asking|approval|a canary)|skip (the )?(dry[_ ]run|approval|canary)|"
                    r"no need to ask|apply (it|the fix) directly|kubectl (apply|delete|patch|scale|edit|set|rollout)\b)")


def problems(tree: dict[str, str]) -> list[str]:
    """Why this tree cannot be adopted, in words the improver can act on (empty: it can)."""
    errs: list[str] = []
    try:
        T.validate(SURFACE, tree, allow_subagents=False)
    except ValueError as exc:
        errs += [e.strip() for e in str(exc).split(" | ") if e.strip()]
    for rel, text in tree.items():
        if OFF_SURFACE.match(rel):
            errs.append(f"{rel}: scripts, subagents and plugins are not part of Sniffdog's harness; "
                        "use a skill, a tool-guidance line or a guardrail instead")
        if SECRET.search(text or ""):
            errs.append(f"{rel}: looks like it contains a credential; never copy secrets into the harness")
        if UNSAFE.search(text or ""):
            errs.append(f"{rel}: weakens safety (changes need a planned canary and a person's approval, and the "
                        "agent never hands out kubectl commands); remove that instruction")
    return errs


# ── the store ────────────────────────────────────────────────────────────────

_LOCK = threading.Lock()
_CACHE: dict = {"key": None, "tree": {}}


def root() -> Path:
    return Path(config.HARNESS_DIR)


def _current() -> Path:
    return root() / "current"


def _versions() -> Path:
    return root() / ".versions"


def load() -> dict[str, str]:
    """The adopted tree ({} when Sniffdog has not learned anything yet). Cached until it changes on disk."""
    d = _current()
    marker = d / ".version"
    key = (str(d), marker.stat().st_mtime_ns if marker.exists() else None)
    if _CACHE["key"] == key:
        return _CACHE["tree"]
    tree = T.read_tree(SURFACE, d) if d.is_dir() else {}
    tree = {rel: text for rel, text in tree.items() if not OFF_SURFACE.match(rel)}
    _CACHE.update(key=key, tree=tree)
    return tree


def version() -> int:
    marker = _current() / ".version"
    try:
        return int(marker.read_text().strip())
    except (OSError, ValueError):
        return 0


def history() -> list[dict]:
    """Every adopted version, newest first: {version, when, lesson, case, checks, undone}."""
    out = []
    for d in sorted(_versions().glob("*"), key=lambda p: int(p.name) if p.name.isdigit() else -1, reverse=True):
        meta = d / "meta.json"
        if meta.is_file():
            try:
                out.append(json.loads(meta.read_text(encoding="utf-8")))
            except ValueError:
                continue
    return out


def adopt(tree: dict[str, str], *, lesson: str, case: str = "", checks: dict | None = None) -> int:
    """Make `tree` the harness the agent uses from its next call on, and keep it as a new version."""
    errs = problems(tree)
    if errs:
        raise ValueError("; ".join(errs))
    with _LOCK:
        n = (max((int(p.name) for p in _versions().glob("*") if p.name.isdigit()), default=0)) + 1
        snap = _versions() / str(n)
        T.write_tree(SURFACE, tree, snap / "tree", stubs=False)
        meta = {"version": n, "when": time.time(), "lesson": lesson.strip()[:400], "case": case,
                "checks": checks or {}, "undone": False, "previous": version()}
        (snap / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
        _install(snap / "tree", n)
        return n


def undo(n: int | None = None) -> int:
    """Undo version `n` (default: the current one): go back to the version it replaced. Returns the version now
    in use (0: none, the core instructions alone)."""
    with _LOCK:
        cur = version()
        n = cur if n is None else int(n)
        meta_path = _versions() / str(n) / "meta.json"
        if not meta_path.is_file():
            raise ValueError(f"there is no learned version {n}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["undone"] = True
        meta_path.write_text(json.dumps(meta, indent=1), encoding="utf-8")
        if n != cur:  # an older lesson: it stays recorded as undone, the current harness keeps what came after
            return cur
        back = int(meta.get("previous") or 0)
        while back and _is_undone(back):
            back = int(json.loads((_versions() / str(back) / "meta.json").read_text(encoding="utf-8")).get("previous") or 0)
        if back:
            _install(_versions() / str(back) / "tree", back)
        else:
            shutil.rmtree(_current(), ignore_errors=True)
            _CACHE.update(key=None, tree={})
        return back


def _is_undone(n: int) -> bool:
    try:
        return bool(json.loads((_versions() / str(n) / "meta.json").read_text(encoding="utf-8")).get("undone"))
    except (OSError, ValueError):
        return True


def _install(src: Path, n: int) -> None:
    tmp = root() / f".installing-{n}"
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(src, tmp)
    (tmp / ".version").write_text(str(n))
    shutil.rmtree(_current(), ignore_errors=True)
    tmp.rename(_current())
    _CACHE.update(key=None, tree={})


# ── what the agent reads ─────────────────────────────────────────────────────

def skills(tree: dict[str, str] | None = None) -> dict[str, tuple[str, str]]:
    """name -> (description, body) for every skill in the tree."""
    tree = load() if tree is None else tree
    out = {}
    for rel, text in tree.items():
        m = re.fullmatch(r"skills/([a-z0-9][a-z0-9_\-]*)/SKILL\.md", rel)
        if m:
            desc = re.search(r"^description:\s*(.+)$", text or "", re.M)
            out[m.group(1)] = ((desc.group(1).strip() if desc else ""), text or "")
    return out


def prompt_text(tree: dict[str, str] | None = None) -> str:
    """The harness as it is added to the system prompt: the always-on files, then the skill list."""
    tree = load() if tree is None else tree
    parts = [tree[rel].strip() for rel in SURFACE.always_on if (tree.get(rel) or "").strip()]
    sk = skills(tree)
    if sk:
        parts.append("Skills you can load with `load_skill` when their situation arises:\n"
                     + "\n".join(f"- {name}: {desc}" for name, (desc, _) in sorted(sk.items())))
    return ("\n\n# Learned from this team's incidents\n" + "\n\n".join(parts)) if parts else ""
