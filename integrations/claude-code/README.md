# Sniffdog for Claude Code

Fixes that prove they work. When Claude fixes something in your Kubernetes cluster, Sniffdog tests the
fix on a copy of the workload, next to an unchanged copy taking the same traffic, and tells you what it
actually did. The original Deployment changes only when you approve a proven fix. The test copies carry the
workload's pod labels, so the Service sends them a share of live traffic: the copy with the fix serves real
requests until the test ends or a guardrail stops it.

## What you get

- **`/sniffdog:prove-fix`**: Claude investigates read-only, writes the fix as a container change
  (image, env or resources), predicts which metric it should move, and submits it to the referee.
  Claude also uses this on its own whenever it's about to fix a live workload.
- **A cluster guard.** It inspects the shell commands Claude Code runs. When Claude reaches for
  `kubectl set/patch/apply/scale/delete`, `helm upgrade` and similar, including wrapped in `timeout`,
  `xargs`, `watch`, a subshell or `sh -c`, the guard steps in. It also catches Claude approving its own
  fix. Changes Sniffdog can test go to the referee, with the submission already written for Claude.
  Anything else asks you first. Read commands (`kubectl get secret` included) and dry runs pass.

  The guard is a safety net, not a security boundary. It cannot see changes made through scripts, other
  tools or API calls. The boundary is a read-only kubeconfig for the agent: see
  [Using Claude Code with Kubernetes safely](https://sniffdog.dev/guides/claude-code-kubernetes).
- **`/sniffdog:verdict <id>`**: the result in one sentence, then the measured effect, its 95% interval,
  and any check it couldn't run.
- **`/sniffdog:scorecard`**: how each AI agent's fixes have done when tested.
- **`/sniffdog:setup`**: checks that everything is installed and connected.

Claude can submit fixes and read verdicts. The plugin's MCP tools have no approve or promote operation.
The approval commands need a person at a terminal (they refuse to run without one, unless
`SNIFFDOG_UNATTENDED_APPROVE=1` is set deliberately), and the guard blocks Claude from running them:

```
sniffdog referee approve <id>    # run the test on a copy; your deployment isn't changed
sniffdog referee promote <id>    # ship a proven fix (or open its pull request)
sniffdog try keep <id>               # keep a change that is on an undo timer
sniffdog tune ...                # put copies of a workload on live traffic to compare settings
```

A command wrapped in `sniffdog try -- ...` is judged like the command it wraps. Claude may always run
`sniffdog try undo` and `sniffdog tune cleanup`: putting things back needs no approval.

## Install

1. Install Sniffdog:

   ```
   curl -fsSL https://sniffdog.dev/install.sh | sh     # macOS, Linux
   irm https://sniffdog.dev/install.ps1 | iex         # Windows (PowerShell)
   ```

   It's a compiled build from a signed release: the installer checks the signature and the SHA-256 before it installs. Check with `sniffdog --version`.
2. In Claude Code:

   ```
   /plugin marketplace add sniffdog-dev/sniffdog_plugin
   /plugin install sniffdog@sniffdog
   ```

3. Run `/sniffdog:setup`. It checks the cluster connection, what your account may do there, and the
   metrics, and says the one thing to do for anything missing. The same check from a terminal is
   `sniffdog doctor --plugin`.

Sniffdog uses your current kubeconfig context and finds the cluster's Prometheus by itself: there is no
URL to set and nothing to port-forward. Claude does the investigating, so the plugin needs no model key of
its own.

Sniffdog never sends cluster data, logs or code to us. It reports usage statistics (version, operating
system, and counts of sessions, fixes and verdicts), and the CLI's first interactive run offers to
register your email, which is optional (press Enter to skip). Set `SNIFFDOG_TELEMETRY=off` to stop the
statistics; registration is then not offered. `sniffdog unregister` deletes your email and this install's
usage records from our server. Details: [sniffdog.dev/privacy](https://sniffdog.dev/privacy).

## Options

Change them with `/plugin`, then sniffdog, then configure.

| Option | Default | |
|---|---|---|
| Cluster guard | `auto` | `auto`: testable fixes go to the referee, other changes ask you. `block`: stop every change. `ask`: always ask. `off`: no guard. |
| Agent name | `claude` | The name Claude's fixes are recorded under on the scorecard. |
| Team address (Team plan) | blank | Blank works on this machine only. On the [Team plan](https://sniffdog.dev/pricing): your team's address (`https://team.sniffdog.dev/t/...`), with Sniffdog Team installed (`sniffdog team install`). |
| Team agent key (Team plan) | blank | The key from `sniffdog referee connect claude` (agent keys are free). It can submit fixes and read verdicts, never approve them. Stored in your OS keychain. |

## What it can test

Changes to one Deployment's containers that a Service routes traffic to: a new image, environment
variables, and resource limits and requests. Only Deployments are supported. For anything else
(ConfigMaps, Services, scaling, Helm values beyond those), or for a workload that fails the clone-safety
check, Sniffdog says it can't test the change on a copy, and you decide how to roll it out. The clone-safety
check is a heuristic: it refuses workloads with no Service, or that look like queue workers or use
PersistentVolumeClaims or host ports. Annotate a Deployment `sniffdog.io/clone-safe=false` to forbid
copying it.

## License

[Apache-2.0](LICENSE). The source is at [github.com/sniffdog-dev/SniffDog](https://github.com/sniffdog-dev/SniffDog).
