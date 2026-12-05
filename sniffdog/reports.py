"""Handovers and postmortems, written from what Sniffdog recorded, as Markdown to paste anywhere.

Both are built from the brief's data (what died, why, what is heading for trouble, what could be saved), the journal
(every change, tune and sandbox), the undo timers and the referee. Nothing is invented: what Sniffdog does not know
(who noticed, what users saw) is left as a marked gap for a person to fill in, and a postmortem says it is a draft.
"""

from __future__ import annotations

import time

from . import kit


def _t(ts: float | None) -> str:
    return time.strftime("%H:%M", time.localtime(ts)) if ts else "?"


def _day(ts: float | None) -> str:
    return time.strftime("%a %b %d %H:%M", time.localtime(ts)) if ts else "?"


def open_sandboxes(now: float) -> list[dict]:
    try:
        from backend.harness import sandboxes as S

        return [r for r in S.all_records() if S.live(r, now)]
    except Exception:  # noqa: BLE001
        return []


def waiting_approval() -> list[dict]:
    """Referee submissions waiting for a person (best effort: the local workspace may not be set up)."""
    try:
        from .backends import get_backend

        return [f for f in (get_backend().fixes(status="awaiting_approval", limit=20) or []) if isinstance(f, dict)]
    except Exception:  # noqa: BLE001
        return []


def handover(b: dict, story: list[dict], timers: list[dict], context: str, now: float) -> str:
    from backend.harness.pricing import usd
    from backend.harness.undo import clock_left

    from .brief_cli import heading_line, headline

    L = [f"# Handover: {context or 'this cluster'}, {_day(now)}", "", f"_{headline(b, context)}_", "",
         "## Still open"]
    opened = 0
    for t in timers:
        what = "; ".join(f"{c['name']}: {', '.join(c['words'])}" for c in t["changes"])
        left = f"{clock_left(t['left'])} left" if t["left"] > 0 else "past its deadline"
        L.append(f"- **On an undo timer:** `{t['id']}` ({what}), {left}. Keep it (`sniffdog try keep {t['id']}`) or "
                 f"undo it (`sniffdog try undo {t['id']}`) before you hand over.")
        opened += 1
    for c in b.get("casualties") or []:
        if c.get("still_dying"):
            L.append(f"- **Still dying:** {c['ref']}: {c['headline']}" + (f", {c['dying_now']} now" if c.get("dying_now")
                                                                           else "")
                     + (f". Next: `{c['next_step']}`" if c.get("next_step") else ""))
            opened += 1
    for h in b.get("heading") or []:
        L.append(f"- **Heading for trouble:** {h['ref']}: {heading_line(h, now)}. Next: `{h['next_step']}`")
        opened += 1
    for s in open_sandboxes(now):
        src = s.get("source") or {}
        L.append(f"- **Sandbox open:** `{s['id']}` (a copy of {src.get('namespace')}/{src.get('deployment')}), until "
                 f"{_t(s.get('expires'))}. Close it with `sniffdog sandbox down {s['id']}` if nobody needs it.")
        opened += 1
    for f in waiting_approval():
        L.append(f"- **Waiting for a person:** fix `{f.get('contract_id') or f.get('id')}` "
                 f"({f.get('fix_class') or f.get('summary') or ''}) needs approval.")
        opened += 1
    if not opened:
        L.append("- Nothing open: no undo timers, nothing dying, nothing heading for trouble.")
    died = [c for c in b.get("casualties") or [] if not c.get("still_dying")]
    if died:
        L += ["", "## Died, and recovered"]
        L += [f"- {c['ref']}: {c['headline']}, last {_t(c.get('last'))}" + (f" ({c['recurrence']})" if c.get("recurrence")
                                                                             else "") for c in died]
    if story:
        L += ["", "## What happened"]
        L += [f"- {_t(e['at'])} {e['workload'] or ''}: {e['words']}" + (f" (`{e['ref']}`)" if e.get("ref") else "")
              for e in story[-25:]]
    s = b.get("savings") or {}
    if s.get("items"):
        L += ["", f"## Could save (about {usd(s['total'])} a month)"]
        L += [f"- {x['ref']}: {x['words']}. Prove it: `{x['next_step']}`" for x in s["items"][:3]]
    L += ["", f"_Written by Sniffdog from what it recorded on this machine. {len(story)} events in this window._"]
    return "\n".join(L) + "\n"


def postmortem(ref: str, b: dict, story: list[dict], context: str, now: float) -> str | None:
    """A blameless draft for one workload, or None when nothing about it was recorded in the window."""
    ns, _, workload = ref.partition("/")
    cas = next((c for c in b.get("casualties") or [] if c["ref"] == ref), None)
    mine = [e for e in story if (e.get("workload") or "") == ref]
    if cas is None and not mine:
        return None
    first = (cas or {}).get("first") or (mine[0]["at"] if mine else None)
    last = (cas or {}).get("last") or (mine[-1]["at"] if mine else None)
    ongoing = bool((cas or {}).get("still_dying"))
    title = f"{ref}: {(cas or {}).get('headline') or 'incident'}"
    L = [f"# Postmortem (draft): {title}", "",
         "> Drafted by Sniffdog from what it recorded. Check every line before sharing; fill in the parts marked "
         "**[fill in]**. Blameless: it describes what happened and what the system did, not who did it.", "",
         "## Summary",
         f"- **What:** {ref}: {(cas or {}).get('headline') or 'trouble'}"
         + (f", and it is still in {cas['dying_now']}" if ongoing and cas.get("dying_now") else "") + ".",
         f"- **When:** first {_day(first)}, last {_day(last)}" + (" (still going)" if ongoing else "")
         + (f", on {context}" if context else "") + ".",
         "- **Impact:** **[fill in: who noticed, what users saw, for how long]**", ""]
    if cas:
        L += ["## What the evidence says"]
        ch = cas.get("change") or {}
        us = ch.get("sniffdog") or {}
        if us:
            L.append(f"- **Changed before it:** {', '.join(us['words'])}, {us.get('minutes_before', 0):.0f} min before "
                     f"the first death (sniffdog {us['tool']} `{us['ref']}`{' by @' + us['by'] if us.get('by') else ''}"
                     f"{', ' + us['fate'] if us.get('fate') else ''}).")
        elif ch.get("words"):
            L.append(f"- **Changed before it:** {', '.join(ch['words'])}.")
        mem = cas.get("memory") or {}
        if mem.get("peak_mi"):
            L.append(f"- **Memory before the last death:** peak {mem['peak_mi']:.0f}Mi"
                     + (f" of a {mem['limit_mi']:.0f}Mi limit" if mem.get("limit_mi") else "")
                     + (f", {mem['trend']}" if mem.get("trend") else "") + ".")
        if cas.get("message"):
            L.append(f"- **Kubernetes says:** {cas['message']}")
        words = cas.get("last_words") or []
        if words:
            from backend.harness.casualties import telling_line

            L.append(f"- **Last words:** `{telling_line(words)}`")
        if cas.get("recurrence"):
            L.append(f"- **Before:** this happened {cas['recurrence']}.")
        cause = {"OOMKilled": "running out of memory", "Crash": "the process crashing", "ImagePull": "an image that "
                 "cannot be pulled", "ConfigError": "missing configuration", "Evicted": "node pressure (evictions)",
                 "Unschedulable": "no room to schedule", "RolloutStuck": "a rollout that cannot finish"}.get(
            cas.get("cause", ""), "this")
        L.append(f"- **Root cause:** **[fill in, or confirm: the evidence above points to {cause}]**")
        L.append("")
    if mine:
        L += ["## Timeline"]
        L += [f"- {_day(e['at'])}: {e['words']}" + (f" (`{e['ref']}`)" if e.get("ref") else "") for e in mine]
        L.append("")
    tries = [e for e in mine if e["kind"].startswith("try.")]
    if tries:
        L += ["## What was done, and did it work"]
        refs = list(dict.fromkeys(e["ref"] for e in tries))
        for r in refs:
            evs = [e for e in tries if e["ref"] == r]
            armed = next((e for e in evs if e["kind"] == "try.armed"), evs[0])
            fate = evs[-1]["kind"].split(".", 1)[-1].replace("_", " ")
            said = evs[-1]["words"] if fate != "armed" and evs[-1]["words"] not in (fate, "kept") else ""
            L.append(f"- `{r}`: {armed['words']} → **{fate}**" + (f": {said}" if said else ""))
        L.append("")
    follow = []
    if cas and cas.get("next_step"):
        follow.append(f"- Next step Sniffdog suggests: `{cas['next_step']}`")
    for h in b.get("heading") or []:
        if h["ref"] == ref:
            follow.append(f"- Still heading for trouble: {h['kind']} forecast says so; `{h['next_step']}`")
    follow.append("- **[fill in: what will stop this from happening again, and who owns it]**")
    L += ["## Follow-ups", *follow, "", f"_Draft written {_day(now)}._"]
    return "\n".join(L) + "\n"


def show(markdown: str, out=None) -> None:
    """Print Markdown nicely, and write it to a file when asked."""
    con = kit.console()
    if out is not None:
        out.write_text(markdown, encoding="utf-8")
        con.print(f"  [ok]✓[/] wrote {out}")
        return
    from rich.markdown import Markdown

    con.print(Markdown(markdown))
