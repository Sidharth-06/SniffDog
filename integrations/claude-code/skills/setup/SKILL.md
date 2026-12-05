---
name: setup
description: Check that Sniffdog is installed and connected, and fix what isn't. Use when the sniffdog tools are missing or failing, or the person asks how to set Sniffdog up in Claude Code.
disable-model-invocation: true
allowed-tools: Bash(sniffdog doctor --plugin), Bash(sniffdog --version)
---

Run `sniffdog doctor --plugin` and tell the person what it found.

- **The command isn't found.** Sniffdog isn't installed on this machine. Offer to install it with the
  official installer, and run it only if the person says yes:
  - macOS or Linux: `curl -fsSL https://sniffdog.dev/install.sh | sh`
  - Windows (PowerShell): `irm https://sniffdog.dev/install.ps1 | iex`

  It downloads the compiled build for this machine, checks its SHA-256, and installs it. After
  installing, the person restarts Claude Code so the sniffdog tools load.
- **A line starts with ✗.** That is something to fix, and the line under it says how. Relay it as it is.
  These are steps for the person (connecting `kubectl` to a cluster, logging in to their cloud,
  installing Prometheus), not for you to run.
- **A line starts with ·.** Optional or informational. Mention it only if it explains a limit, such as
  "can investigate, but can't create the copies a fix is tested on".
- **Every line is ✓.** Check that the sniffdog tools (`submit_fix`, `get_verdict`, `scorecard`) are
  available to you. If they aren't, ask the person to run `/mcp` and reconnect `sniffdog`.

No model key is needed for the plugin: you do the investigating. Sniffdog finds the cluster from the
current kubeconfig context, and finds its Prometheus by itself.

End with one line per check: what passed, and the one thing to fix if anything failed. Then mention the
plugin's options, which they can change with `/plugin`, then sniffdog, then configure:
- **Cluster guard**: auto (default), block, ask or off
- **Team address** and **agent key**: only on the Team plan (https://sniffdog.dev/pricing), and only with Sniffdog
  Team installed on this machine (`sniffdog team install`); `sniffdog doctor` says whether it is
