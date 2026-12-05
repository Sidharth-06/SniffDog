"""`sniffdog setup`: paste an API key and it is checked with a real call; the provider is worked out from the key."""

from __future__ import annotations

import sys
from typing import Optional

import typer
from rich.markup import escape
from rich.table import Table

from . import llm


def _console():
    from .cli import console

    return console


def _where_label(store: llm.KeyStore, provider: str) -> str:
    where = store.where(provider)
    if where is None:
        return "[bad]no key[/]"
    return {"keychain": "keychain"}.get(where, where)


def _store_label(store: llm.KeyStore) -> str:
    return "your OS keychain" if store.keyring is not None else f"a private file ({store.file})"


def _chain(cfg: llm.LLMConfig) -> list[str]:
    """The models the agent will really use, including a key that is only in the environment."""
    import os

    return llm.effective_chain(os.environ, cfg)


def _show(store: llm.KeyStore, cfg: llm.LLMConfig) -> None:
    con = _console()
    budget = (f"[muted]session budget: {f'${cfg.budget_usd:.2f}' if cfg.budget_usd else 'no limit'}"
              + (f" · your prices: {', '.join(f'{m} ${v[0]:g}/${v[1]:g}' for m, v in cfg.prices.items())}"
                 if cfg.prices else "") + "[/]")
    chain = _chain(cfg)
    if not chain:
        con.print("No models yet. Run [accent]sniffdog setup[/] to add one.")
        con.print(budget)
        return
    t = Table(box=None, show_header=True, header_style="muted", pad_edge=False)
    t.add_column("")
    t.add_column("model")
    t.add_column("key")
    for i, spec in enumerate(chain):
        t.add_row("primary" if i == 0 else f"fallback {i}", escape(spec), _where_label(store, spec.split(":")[0]))
    con.print(t)
    con.print(budget)


def _check(store: llm.KeyStore, cfg: llm.LLMConfig) -> bool:
    con = _console()
    chain = _chain(cfg)
    if not chain:
        con.print("No models to check. Run [accent]sniffdog setup[/] first.")
        return False
    all_ok = True
    for spec in chain:
        provider, _, model = spec.partition(":")
        key = store.get(provider) if provider in llm.PROVIDERS else None
        if provider in llm.PROVIDERS and not key:
            con.print(f"  [bad]✗[/] {escape(spec)}  [muted]no key - run `sniffdog setup --provider {provider}`[/]")
            all_ok = False
            continue
        if provider not in llm.PROVIDERS:
            con.print(f"  [muted]·[/] {escape(spec)}  [muted]not checked (no key needed)[/]")
            continue
        r = llm.check_key(provider, key, model=model)
        if r.ok:
            con.print(f"  [ok]✓[/] {escape(spec)}  [muted]{r.models} models · {escape(r.detail)}[/]")
        else:
            all_ok = False
            con.print(f"  [bad]✗[/] {escape(spec)}  {escape(r.advice)}  [muted]({escape(r.detail)})[/]")
    return all_ok


def _pick_provider() -> str:
    con = _console()
    ids = list(llm.PROVIDERS)
    t = Table(box=None, show_header=False, pad_edge=False)
    t.add_column(style="accent", justify="right")
    t.add_column()
    t.add_column(style="muted")
    for i, pid in enumerate(ids, 1):
        p = llm.PROVIDERS[pid]
        t.add_row(str(i), p.name, p.note)
    con.print(t)
    while True:
        raw = typer.prompt("Provider", default="1").strip().lower()
        if raw.isdigit() and 1 <= int(raw) <= len(ids):
            return ids[int(raw) - 1]
        if raw in llm.PROVIDERS:
            return raw
        con.print(f"  [bad]pick 1-{len(ids)}[/]")


def _try_key(store: llm.KeyStore, cfg: llm.LLMConfig, provider: str, key: str, model: Optional[str]) -> bool:
    """Check a key with a real call; when it works, keep it and put its model on the chain."""
    con = _console()
    p = llm.PROVIDERS[provider]
    chosen = model or p.default_model
    con.print(f"  [muted]checking the {p.name} key…[/]")
    r = llm.check_key(provider, key, model=chosen)
    if not r.ok:
        con.print(f"  [bad]✗[/] {escape(r.advice)}  [muted]({escape(r.detail)})[/]")
        return False
    con.print(f"  [ok]✓[/] {p.name} key works · {r.models} models · {escape(r.detail)}")
    from . import telemetry

    telemetry.event("model_connected", provider=provider)
    store.set(provider, key)
    spec = f"{provider}:{chosen}"
    cfg.chain = [s for s in cfg.chain if s.split(":")[0] != provider] + [spec]
    cfg.save()
    if cfg.chain[0] == spec:
        con.print(f"  saved to {_store_label(store)} · [bold]{escape(spec)}[/] is your model")
    else:
        con.print(f"  saved to {_store_label(store)} · [bold]{escape(spec)}[/] is a fallback, used when "
                  f"{escape(cfg.chain[0])} is unavailable")
    return True


def _where_to_get_one() -> Table:
    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
    t.add_column(style="accent", no_wrap=True)
    t.add_column(no_wrap=True)
    t.add_column(style="muted")
    for p in llm.PROVIDERS.values():
        t.add_row(p.name.split(" (")[0], p.keys_url.removeprefix("https://"), p.note)
    return t


def guided(store: llm.KeyStore, cfg: llm.LLMConfig, model: Optional[str] = None) -> bool:
    """One question: the key. Whose it is comes from the key itself; the model is that provider's recommended one."""
    con = _console()
    con.print("Paste an API key from any of these. It is checked with one real call and kept in "
              f"{_store_label(store)}, never in a config file.\n")
    con.print(_where_to_get_one())
    con.print()
    while True:
        key = typer.prompt("API key", hide_input=True).strip()
        provider = llm.detect_provider(key)
        if provider is None:
            con.print("  [muted]That key doesn't say which provider it is for.[/]")
            provider = _pick_provider()
        if _try_key(store, cfg, provider, key, model):
            return True
        if not typer.confirm("Try a different key?", default=True):
            return False


def setup(
    provider: Optional[str] = typer.Option(None, help="anthropic, openai, groq, google, openrouter or opencode "
                                                      "(worked out from the key when omitted)"),
    model: Optional[str] = typer.Option(None, help="model for that provider (default: its recommended cheap one)"),
    key_stdin: bool = typer.Option(False, "--key-stdin", help="read the key from stdin (CI, scripts)"),
    check: bool = typer.Option(False, "--check", help="test every key in the chain with a real call"),
    show: bool = typer.Option(False, "--show", help="show the chain and where each key lives"),
    remove: Optional[str] = typer.Option(None, "--remove", help="forget a provider's key and drop it from the chain"),
    budget: Optional[float] = typer.Option(None, "--budget", help="stop a session once it has cost this many USD "
                                                                  "(0 = no limit)"),
    price: Optional[str] = typer.Option(None, "--price", help="set a model's price per 1M tokens: "
                                                              "MODEL=INPUT,OUTPUT (e.g. openai/gpt-oss-120b=0,0)"),
    slack: bool = typer.Option(False, "--slack", help="connect Slack: the brief and every change in a channel, with "
                                                      "Keep / Undo / Approve buttons"),
):
    """Connect a model: paste an API key and see it answer. Run it again to add a fallback for when one is down."""
    con = _console()
    if slack:
        return setup_slack()
    store, cfg = llm.KeyStore(), llm.LLMConfig.load()
    if budget is not None:
        cfg.budget_usd = budget if budget > 0 else None
        cfg.save()
        con.print(f"Session budget: {f'${budget:.2f}' if budget > 0 else 'no limit'}.")
        return
    if price is not None:
        model_name, _, nums = price.partition("=")
        try:
            inp, out = (float(x) for x in nums.split(","))
        except ValueError:
            con.print("[bad]use --price MODEL=INPUT,OUTPUT[/] (USD per 1M tokens), e.g. openai/gpt-oss-120b=0.15,0.60")
            raise typer.Exit(2) from None
        cfg.prices[model_name.strip()] = [inp, out]
        cfg.save()
        con.print(f"{escape(model_name.strip())}: ${inp:g} in / ${out:g} out per 1M tokens.")
        return
    if show:
        _show(store, cfg)
        return
    if check:
        raise typer.Exit(0 if _check(store, cfg) else 1)
    if remove:
        store.delete(remove)
        cfg.chain = [s for s in cfg.chain if s.split(":")[0] != remove]
        cfg.save()
        con.print(f"Removed {escape(remove)}.")
        _show(store, cfg)
        return
    if provider and provider not in llm.PROVIDERS:
        con.print(f"[bad]unknown provider {escape(provider)}[/]; use one of: {', '.join(llm.PROVIDERS)}")
        raise typer.Exit(2)
    if key_stdin:  # scripts: one key on stdin, no questions
        key = sys.stdin.readline().strip()
        provider = provider or llm.detect_provider(key)
        if provider is None:
            con.print("[bad]that key doesn't say which provider it is for[/]; add --provider "
                      f"({', '.join(llm.PROVIDERS)})")
            raise typer.Exit(2)
        ok = _try_key(store, cfg, provider, key, model)
    elif provider:  # a named provider: just its key
        p = llm.PROVIDERS[provider]
        con.print(f"  [muted]get a key at {p.keys_url}[/]")
        ok = False
        while not ok:
            ok = _try_key(store, cfg, provider, typer.prompt(f"{p.name} API key", hide_input=True).strip(), model)
            if not ok and not typer.confirm("Try a different key?", default=True):
                break
    else:
        con.print("[accent]sniffdog[/] · model setup\n")
        if cfg.chain:
            _show(store, cfg)
            con.print("\n[muted]Adding another key makes it a fallback for when the first is down.[/]\n")
        ok = guided(store, cfg, model)
    if not ok:
        raise typer.Exit(1)
    con.print(f"\n[ok]Ready.[/] {' → '.join(escape(s) for s in cfg.chain)}")
    con.print("[muted]Next: `sniffdog` opens the agent · `sniffdog doctor` checks the cluster and metrics[/]")

def setup_slack() -> None:
    """Connect a Slack app (Socket Mode, so nothing needs a public URL) and check it can post."""
    import json as _json

    from . import slack
    from .cli import _require_person

    _require_person("connecting Slack")
    con = _console()
    con.print("[bold]1.[/] At https://api.slack.com/apps choose [bold]Create New App > From a manifest[/], pick your "
              "workspace and paste:\n")
    con.print(_json.dumps(slack.MANIFEST, indent=2), soft_wrap=True, markup=False)
    con.print("\n[bold]2.[/] Install it to the workspace, then copy two tokens:")
    con.print("   [muted]OAuth & Permissions > Bot User OAuth Token (xoxb-...)[/]")
    con.print("   [muted]Basic Information > App-Level Tokens > Generate, scope connections:write (xapp-...)[/]\n")
    bot = typer.prompt("Bot token (xoxb-...)", hide_input=True).strip()
    app = typer.prompt("App-level token (xapp-...)", hide_input=True).strip()
    if not bot.startswith("xoxb-") or not app.startswith("xapp-"):
        con.print("[bad]those do not look like a bot token (xoxb-) and an app-level token (xapp-)[/]")
        raise typer.Exit(2)
    channel = typer.prompt("Channel for the brief and changes (e.g. #oncall)").strip()
    who = typer.prompt("Slack user IDs who may Keep and Approve (comma-separated; Enter for anyone in the channel)",
                       default="", show_default=False).strip()
    from slack_sdk import WebClient

    try:
        auth = WebClient(token=bot, timeout=15).auth_test()
    except Exception as exc:  # noqa: BLE001
        con.print(f"[bad]Slack refused the bot token[/]: {str(exc).splitlines()[0][:160]}")
        raise typer.Exit(1) from None
    store = llm.KeyStore()
    store.set(slack.BOT, bot)
    store.set(slack.APP, app)
    slack.save_settings(channel, [u.strip() for u in who.split(",") if u.strip()])
    ok, why = slack.post(":dog: Sniffdog is connected. The brief and every change made with `sniffdog try` will "
                         "land here; the buttons work while `sniffdog brief --live` runs.", [])
    if not ok:
        con.print(f"[bad]connected as {auth.get('user')}, but could not post in {channel}[/] ({why}). Invite the app "
                  "to the channel (`/invite @Sniffdog`) and run this again.")
        raise typer.Exit(1)
    con.print(f"[ok]✓[/] connected to {auth.get('team')} as {auth.get('user')}, posting in {channel}.")
    con.print("  [muted]Post a brief:[/] [accent]sniffdog brief --slack app[/]   [muted]Buttons and live deaths:[/] "
              "[accent]sniffdog brief --live[/]")
