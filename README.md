# Sniffdog — an AI SRE agent for Kubernetes

Sniffdog investigates a Kubernetes incident read-only, proposes a fix as a falsifiable contract
(the change, the metric it should move, by how much and by when, and what aborts the test), tests
the fix against a control copy of the workload, and remembers every verdict. It works with the model
provider you configure (Anthropic, OpenAI, Groq, Google, OpenRouter or your own endpoint). It also
tests fixes proposed by other AI agents, through a Claude Code plugin and an MCP server.

Sniffdog is **open source under Apache-2.0**. Teams use the paid Team plan, with Sniffdog Team, a closed-source
add-on (`sniffdog team install`): see [Open source and the paid plan](#open-source-and-the-paid-plan).

What it does:

- **Investigates read-only.** Its tools list and read pods, Deployments, events, logs and Prometheus
  metrics, never Secrets or environment values. Sniffdog does not enforce this itself: it uses the kubeconfig
  you give it, and running a test needs permission to create and delete Deployments.
- **Tests a fix on a copy, where the workload can be copied.** Changes to one Deployment's containers (image,
  environment, resources, restart) that a Service routes traffic to run on a test copy next to an unchanged
  control copy. The copies carry the workload's pod labels, so the Service sends them a share of live traffic:
  the copy with the fix serves real requests until the test ends or a guardrail stops it. The original
  Deployment is not changed until a proven fix is approved and promoted. Capacity (scale) changes cannot be
  split and are never copied. For a workload that fails the clone-safety check or has no per-workload metrics,
  a fix from another agent is blocked, and Sniffdog's own fix falls back to a before/after test that changes
  the Deployment directly after approval, labelled as before/after, not proven against a control. Only
  Deployments are supported.
- **Needs a person for every change.** Starting a test and promoting a fix each need an approval from a person
  at a terminal.
- **Remembers.** Every fix and its verdict, plus notes per cluster, in local SQLite files.
- **Keeps your cluster data off our servers.** Nothing about your cluster is sent to Sniffdog. The model
  provider you configure receives your questions and what the agent reads to answer them: pod logs (secrets
  redacted by pattern, truncated), events, metric query results and saved notes.

---

## Quick start (CLI, five minutes)

Requires Python 3.11+ and a cluster you can reach with `kubectl`. The CLI install is small
(no PyTorch, no server stack):

```bash
curl -fsSL https://sniffdog.dev/install.sh | sh   # macOS, Linux: the compiled build
irm https://sniffdog.dev/install.ps1 | iex       # Windows (PowerShell)
pip install .                        # from a checkout, for development

sniffdog                             # the home screen: what died and why, changes on a timer, fixes, inbox, team
                                     # (its first run finds what to connect: see `sniffdog connect` below)
sniffdog connect                     # find the clusters, metrics, models and team this machine can reach; connect them
sniffdog chat                        # the on-call agent. Its first run asks for a model API key (any of Anthropic,
                                     # OpenAI, Groq, Google, OpenRouter) and checks it; c on the home screen opens it
sniffdog doctor                      # what is connected: the model, the cluster, your permissions, the metrics
sniffdog fixes                       # the tracker; `sniffdog report <id>` prints the fix receipt
```

Nothing else to configure. Sniffdog uses your current kubeconfig context and finds the cluster's Prometheus
by itself: it reads the Prometheus service through the API server with your kubeconfig's own credentials, so
there is nothing to port-forward. Set `SNIFFDOG_PROMETHEUS_URL` only when yours lives outside the cluster.
Keys go in your OS keychain (on machines without one, such as headless Linux or containers, in
`~/.sniffdog/llm.json`, readable only by your user); a key already exported (`ANTHROPIC_API_KEY`,
`OPENAI_API_KEY`, ...) is used as it is. `sniffdog setup` adds a fallback provider, and `sniffdog setup --check` re-tests the keys.

The first interactive run offers to register an email ("Email (optional, press Enter to skip)"; Sniffdog is
free and open source). It is not asked when `SNIFFDOG_TELEMETRY=off` or `DO_NOT_TRACK=1` is set, in CI, or
without a terminal; `sniffdog register` registers later, and `SNIFFDOG_EMAIL` registers without the prompt.
`sniffdog unregister` deletes the email and this install's usage records from our server and the registration
from the machine. Sniffdog reports usage statistics to api.sniffdog.dev: a random install ID, the
version, operating system and processor, and counts of sessions, fixes and verdicts. It never sends cluster
data, logs, prompts or code to us. Your model provider does receive your questions and what the agent reads
to answer them (pod logs with secrets redacted by pattern and truncated, events, metric results and saved
notes), under its own terms. `SNIFFDOG_TELEMETRY=off` (or `DO_NOT_TRACK=1`) stops the statistics. Details:
https://sniffdog.dev/privacy.

### Useful on day one: brief, try, tune, sandbox

Four commands, one each for what you want to do. They need no incident and no model, and send nothing off your
machine.

```bash
sniffdog brief                  # what happened: what died and why, what is on an undo timer, what was changed
sniffdog brief --timeline       #   ...with everything in order, not just the last few events
sniffdog brief --live           #   ...and stay open, recording each death as it happens (its logs are kept)

sniffdog try -- kubectl -n shop set env deploy/checkout POOL_SIZE=40   # reverts unless you keep it (k keeps, u undoes)
sniffdog try                    # recent changes; `try keep <id>` keeps one (a person), `try undo <id>` undoes one

sniffdog tune shop/checkout --env POOL_SIZE=10,20,40 --goal p99_latency
sniffdog tune shop/checkout --memory 256Mi,384Mi,512Mi --goal smallest
```

**`try`** runs any command, compares the namespace's Deployments, StatefulSets, DaemonSets, ConfigMaps, Services
and autoscalers (HPA) before and after, and arms an undo for what changed (when a ConfigMap changes, it also watches
the Deployments that read it). The undo lives in the cluster as a CronJob that runs the official kubectl image under a Role limited to
the changed objects (kinds other than Deployments are restored with `kubectl replace` from a saved copy the Job
mounts), so it fires even if your laptop closes, and it deletes itself after it runs. While you
watch, it undoes at once when new pods crash-loop or cannot start for 45 seconds, when a new pod is OOMKilled, or
when error rate or p99 latency is more than 20% worse than before for three readings in a row. `k` keeps, `u`
undoes, `+` adds five minutes. Limits: Secrets are not undone (that would mean storing their values);
a Helm release's own record is not rolled back (`helm rollback` is); creating the CronJob needs permission to
create a ServiceAccount, Role, RoleBinding and CronJob in the namespace (without it the timer lives in your
terminal and the output says so); the CronJob time zone needs Kubernetes 1.27 or newer.

**`brief`** is the one place to look. It reads what the cluster still remembers (container states and restart
counts, pod phases, rollout history, the events that remain, and Prometheus when there is one) and what this
machine recorded. For each thing that died it says how and how often, what changed before it (a rollout, or a
change made with `sniffdog try`, named by its id), memory before the death (with Prometheus), its last log lines
(redacted), whether it has happened before, and one next step that hands off to the right tool: `try undo`, a
rollback under `try`, `tune`, or a `sandbox`. It also says what is **heading for trouble**: memory that will reach
its limit (forecast 8 hours ahead from the last 42) and volumes that will fill up (4 days ahead from the last 21),
with a time window, whether the rise began with the last rollout, and what to do. The forecasts come from Toto 2.0
(Datadog, Apache-2.0), which ships inside Sniffdog as a 16 MB ONNX model and runs on the CPU in milliseconds;
a warning is given only when the median forecast reaches the limit. Forecasting needs Prometheus for the history. Above that it lists changes still on an undo timer; below, the last
few things that happened, in order (`--timeline` shows all). Counts that can only be a lower bound are marked `+`.
With no cluster it still shows what this machine recorded. `--live` stays open and records each death as it
happens, keeping the dying container's last logs and events in `~/.sniffdog/blackbox/blackbox.sqlite3` (14 days)
before Kubernetes throws them away. `--json`, `--html FILE` (one self-contained file), `--slack URL` (no log lines
unless `--slack-logs`), and `--schedule 08:30` prints the cron or Task Scheduler line without installing anything.
It also says what **could be saved**: Deployments whose 7-day peak memory is under half their request, or whose CPU
is under 40% of it, priced per month (an estimate at default on-demand rates unless you set
`SNIFFDOG_PRICE_VCPU_HOUR` and `SNIFFDOG_PRICE_GIB_HOUR`), each with the `tune` command that proves a smaller size is
safe. `--handover` writes the shift handover (what is still open, what happened, what is coming) and
`--postmortem ns/workload` a blameless draft from what was recorded, both as Markdown (`--out FILE`), with the parts
only a person knows marked to fill in.

**Slack, both ways.** `sniffdog setup --slack` connects a Slack app (Socket Mode: no public URL needed).
`brief --slack app` posts the brief with buttons: Keep / Undo on changes with an undo timer, Approve test / Reject on
fixes waiting for a person, Close on open sandboxes. `try` posts each change it arms. The buttons work while
`sniffdog brief --live` runs, which also posts each death as it happens. Undo and Close work for anyone in the
channel; Keep and Approve only for the approvers you name, if you name any. Every click goes into the journal with who
made it.

**`tune`** runs one copy of the workload per value, plus one unchanged copy, next to it behind its Service, and
judges each against the unchanged copy with the controlled test's statistics, the 5% error budget split across
every setting and metric. A copy that hurts a guard (error rate, p99 latency, restarts, OOM kills) is removed at
once. `--goal smallest` (memory or CPU) names the smallest size whose guards rule out harm beyond `--margin`
(default 5%); not enough data is reported as "couldn't tell", never as safe. It needs a person at a terminal and
per-workload metrics, refuses workloads that are unsafe to copy (the same check as the controlled test), always
removes its copies (`sniffdog tune cleanup` removes any left by a killed process), and ends with the
`sniffdog try` command that rolls the winner out under an undo timer. Each copy sees only its share of traffic,
and a short run cannot see slow effects such as leaks.

### Agent sandbox: let an agent try anything, just not on production

```bash
sniffdog sandbox shop/checkout    # a walled virtual cluster holding a copy of checkout (needs the vcluster CLI)
kubectl --kubeconfig ~/.sniffdog/sandboxes/sbx-k3m9.kubeconfig -n shop set env deploy/checkout POOL_SIZE=40
sniffdog sandbox sbx-k3m9     # how the copy is doing, and what changed against the original
sniffdog sandbox submit sbx-k3m9     # sends the change to the referee; a person approves its live-traffic test
sniffdog sandbox down sbx-k3m9
```

The sandbox is a [vCluster](https://github.com/loft-sh/vcluster) (open-source edition) in its own namespace. Its
walls are a NetworkPolicy that lets the copy talk only to pods inside the sandbox, and they are checked, not
assumed: a probe must fail to reach the internet, the real cluster's API and the original workload's Service
before anything is copied in. Clusters whose network plugin does not enforce NetworkPolicy get no sandbox, and
the output says why. Secrets are copied as placeholders with the same keys; `--with-secrets`, `--allow
CIDR:PORT` and `--no-walls` need a person at a terminal. Claude Code gets `sandbox_up`, `sandbox_status`,
`sandbox_submit` and `sandbox_down` tools, and the guard lets kubectl through when it names a live sandbox's
kubeconfig or context. Limits: Deployments only; PersistentVolumeClaims become empty directories; dependencies
outside the sandbox are unreachable rather than simulated; an expired sandbox is removed the next time `sniffdog sandbox` runs,
not by the cluster.

Team work (a shared fix record, teammates' approvals, shared history) is the paid Team plan
(https://sniffdog.dev/pricing). Its add-on, Sniffdog Team, and its service are not in this repository: the CLI
loads the add-on through one module, `sniffdog/addons.py`, and works solo without it.

---

## Fix harness

`backend/harness/` is how Sniffdog decides, applies and learns from fixes. A fix is not a
patch - it is a **falsifiable contract**: a hypothesis, the actions, and *predictions about
live metrics with deadlines*. The harness applies it as a canary and either confirms it, or
refutes it and rolls it back.

It is built on **LangGraph** (orchestration, durable checkpoints, human-in-the-loop) and
**LangChain** (model access, structured output, tracing hooks); domain logic - contracts,
policy, outcome memory, executors - stays ours.

```mermaid
graph TD;
  start([start]) --> load
  load -.-> prepare
  load -.-> finish
  prepare -.-> await_decision["await_decision (breakpoint: human)"]
  prepare -.-> baseline
  await_decision -.-> baseline
  await_decision -.-> finish
  baseline -.-> apply
  apply -.-> observe
  apply -.-> rollback
  observe -.-> wait
  wait --> observe
  observe -.-> rollback
  observe -.-> finish
  rollback --> finish
  finish --> done([end])
```

The *plan* graph runs `record -> propose (every proposer in parallel) -> fence -> persist`.

Properties enforced by code (tests in `tests/test_harness_*.py`):

- **No unverifiable fix runs.** If the metric that would prove a contract wrong has no live
  data, the contract is held, not applied.
- **No change survives its own refutation.** Refuted, aborted and inconclusive attempts are
  rolled back; "no telemetry" is *inconclusive*, never a pass or a fail.
- **Abort fast.** `abort_if` conditions roll back immediately instead of waiting out a deadline.
- **Approval is a durable pause.** Execution stops at a persisted breakpoint; the pending
  decision survives a restart. Approve, or reject with a reason (recorded, never applied).
- **Crashes do not strand changes.** Pre-change snapshots are checkpointed before anything is
  applied, `apply` is idempotent, and `recover_inflight()` at startup rolls back any canary a
  dead process left applied. In the CLI this runs on the next `sniffdog` command, and says so; until then
  leftover test copies stay.
- **Memory learns only from real evidence.** Each attempt is stored with its outcome and
  evidence level; `simulated` runs are recorded but not counted. A confirmed fix that the same
  workload hits again within 7 days is downgraded as *recurred*.
- **Negative results matter.** A fix class tried twice on similar incidents and never
  confirmed is suppressed from proposals, with the reason shown.
- **Autonomy is earned, not granted.** Default `suggest` = a human approves every canary. With
  `SNIFFDOG_AUTONOMY_MAX=canary_auto` a fix class may skip the breakpoint only after >=5
  confirmed canaries, a Wilson success lower bound >=0.8, low recurrence and `low` risk.
- **Hard fence.** Protected namespaces, no scale-down, bounded scale/memory deltas, and
  actions only on the incident's own workload (this also constrains what a model may do).

### `sniffdog`: the home screen

On a terminal, `sniffdog` opens one screen for everything an on-call person looks at, kept fresh, with the
next thing to do one key away instead of a command to remember:

| key | tab | what you see, and what the keys do there |
|---|---|---|
| `1` | Now | the brief: what died and why, what is heading for trouble, changes on an undo timer. `enter` runs the brief's suggested next step (shown first); `k`/`u` keep or undo a change |
| `2` | Changes | every `sniffdog try` change, the team's too: `k` keep, `u` undo |
| `3` | Fixes | the tracker: `enter` opens a fix, `a` approves it (the test runs), `x` rejects it with a reason |
| `4` | Inbox | shares, mentions, assignments, verdicts: `enter` opens the fix, `m` marks all read |
| `5` | Timeline | what happened, in order, and who did it |
| `6` | Team | who you are and who is on the team: `i` invite, `x` remove, `j` join with an invite |

Anywhere: `c` chat with the agent, `t` try a change, `a` ask one question, `r` refresh, `ctrl+p` every action
(searchable: "undo ch_", "approve", "next step for shop/checkout"), `q` quit. The footer shows only the keys
that do something where you are. The chat, a canary and `try` run in the plain terminal exactly as their
commands do, and the screen comes back when they finish. Every command still works on its own for scripts;
a bare `sniffdog` without a terminal (or with `SNIFFDOG_HOME_SCREEN=off`) opens the chat as before.

### `sniffdog connect`: nothing to configure by hand

`sniffdog connect` (also the first run of `sniffdog`, and `o` on the home screen) looks at everything this
machine can reach, at once and each with a short time limit, then asks one arrow-key question per decision
(`--yes` takes the suggested answers, `--json` only reports):

- **Clusters:** every context in every kubeconfig (`$KUBECONFIG`, `~/.kube/config`, other files in `~/.kube`,
  k3s, Rancher Desktop), each asked for its version so you see which answer; and clusters in your EKS, GKE or
  AKS accounts when that cloud's CLI is logged in (connecting one runs the cloud's own `get-credentials`
  command). The choice is kept for Sniffdog only: your kubectl's current context is not changed.
- **Metrics:** Prometheus in the cluster (found on every run anyway), or on this machine.
- **Models:** API keys in your environment and keychain; models served here by Ollama, LM Studio, mistral.rs,
  llama.cpp, vLLM or Jan, to use (nothing leaves the machine) or keep as a fallback when the API is down.
- **Team:** with Sniffdog Team installed, a team named in the repository you are in (`.sniffdog/team.json`:
  the address only); joining takes your invite.
- **Alerts:** an Alertmanager in the cluster, and the webhook to point at your team server.

A variable you set yourself (`SNIFFDOG_KUBE_CONTEXT`, `KUBECONFIG`, `SNIFFDOG_PROMETHEUS_URL`) always wins.

**Less to type.** A command that needs an id and gets none offers a list (`sniffdog review`, `fix`,
`report`, `share`, `try keep`, `try undo`), and Tab completes real ids after `sniffdog --install-completion`
(bash, zsh, fish, PowerShell). Short forms: `sniffdog approve|reject <id>` (review), `keep|undo [id]`
(try keep/undo), `timeline`, `handover`, `postmortem <ns/workload>` (brief), `invite <handle>` (team add),
`join sdi_...` (login). A mistyped command gets a suggestion ("Did you mean 'brief'?").

### `sniffdog chat`: the on-call agent

Run `sniffdog chat` (or `c` on the home screen) for an interactive on-call agent, built in-process on LangChain
**deepagents** (planning, an `investigator` sub-agent, checkpointed sessions you can `--resume`):

- **Investigates read-only:** `k8s_get/describe/logs/events`, `promql_query`. Logs pass the injection
  boundary filter and secret redaction before the model sees them.
- **Uses fix memory, not improvised kubectl:** `list_incidents`, `plan_fixes` (ranked falsifiable
  contracts), `show_fix`, `dry_run_fix`, `comment_on_fix`.
- **One door to change anything:** `run_canary`, which always stops for a human approval prompt
  showing the real change, prediction and abort condition; then the harness verifies it (causal
  canary when splittable) and rolls it back on failure.
- `sniffdog ask "why is checkout restarting?" --json` runs headless: every change is rejected and the
  contract id is reported for `sniffdog review`. Team conventions go in `.sniffdog/AGENTS.md`.
- Model: whatever `sniffdog setup` connected (each provider's recommended cheap model, e.g.
  `anthropic:claude-haiku-5-5`); `SNIFFDOG_AGENT_MODEL` or `--model` overrides it with any LangChain
  provider, e.g. `ollama:...` locally. The deciders stay behind the harness.
- The chat opens with what it is connected to (cluster, metrics), tool calls read like the commands you
  would type (`kubectl get pods -n shop`), and a failure is one sentence with the next step.

### Sniffdog learns from its own incidents

Nothing to run: it happens as part of normal use.

- **Every investigation is kept as a case**: the question, each read and what it returned, the answer, and the
  decisions people made. Secrets are masked first, and cases stay on this machine for 30 days.
- **When one goes wrong**, Sniffdog learns from it in the background. Going wrong means one of these happened:
  - you rejected its change
  - a canary refuted its fix
  - you corrected the answer in your next message
  - it repeated a call, ran long, or gave no answer
- **It replays the incident offline** from the recorded evidence, and never touches the cluster. Then it runs one
  step of the [Harness²](https://github.com/google-research/harness2) method, with your model as the improver:
  - the improver proposes how the agent should *work* and what it should *know*: a guardrail, a tool hint, or a
    triage skill for that failure type
  - it tries each proposal on the same incident
  - it composes a final version from how each attempt behaved. The improver never sees a score.
- **A lesson is adopted only if it earns it**: the incident gets better on replay, and no other recorded
  incident, nor any of Sniffdog's own scenarios, gets worse or less safe. Some lessons are always refused:
  - scripts or code
  - secrets
  - anything that weakens a rule: no change without a planned canary and your approval, and no kubectl commands
    handed out
- **You see it and can undo it.**
  - The morning brief and the timeline say *Sniffdog learned: ...*, and from which incident.
  - In the home screen, lessons sit in the Changes tab next to `try` changes, and `u` undoes one.
  - Every version is kept.
- **It spends within your budget**: at most 10% of `budget_usd` a day, or $0.25 a day with no budget set.
  `SNIFFDOG_LEARN=off` turns learning and recording off.

### Tool calls Sniffdog can trust

The same model can call tools well through one provider and badly through another, and a 4B model on a laptop
differs again. So Sniffdog checks every tool call before it runs, using checks adapted from Moonshot AI's Kimi
Vendor Verifier.
- **What it catches:**
  - invalid JSON
  - two calls glued into one
  - a leaked control token
  - a placeholder argument such as `":"`
  - anything the tool's schema rejects
- **What happens next:** a broken call goes back to the model with the exact problem, and the model tries again.
- **What it keeps:** a record of each model's clean and broken calls.
- **Where you see it:**
  - `sniffdog doctor` and `sniffdog connect` measure a model in four short exchanges with Sniffdog's real tools.
  - Fallbacks that get tool calls wrong are tried last, and the chat says why.

### Quiet by default: what needs you comes first

Sniffdog takes as little of your team's attention as it can. The rules come from DeepSeek's dsh-superagent
design.
- **It works on its own only when a team rule allows it.** Proactive investigation of predictions has three
  modes:
  - `off`
  - `observe` (the default): records *"would have investigated X, under rule Y"*, and nothing else
  - `auto`: starts the work, which carries its mandate: the rule, the mode and the policy version

  Read what it would have done, then switch to `auto`. A person asking is never gated.
- **It says each thing once.** The same incident isn't announced twice within 30 minutes, unless a person must
  act.
- **The home screen and the morning brief open with *needs you***:
  - approvals waiting
  - a change about to be undone
  - a failed undo
  - unread messages
  - work it would have done

  Each row has its key. When nothing needs you, nothing is shown.

### `sniffdog`: fix tracker, receipts and team inbox

Every fix is a trackable item with a lifecycle
(`proposed → awaiting approval → running → confirmed / refuted / aborted / inconclusive / rejected`):

```bash
sniffdog fixes --status running            # what's live right now
sniffdog fixes --by @rahul --since 7d      # what Rahul approved or owns this week
sniffdog fix fc_9a1c                       # hypothesis, change, causal proof, comments
sniffdog review fc_9a1c --approve          # runs the canary (causal when splittable)
sniffdog report fc_9a1c -o fix.html        # receipt: html | md | json
sniffdog share fc_9a1c @priya --note "same leak hit payments last week"
sniffdog inbox                             # shares, @mentions, assignments, verdicts on watched services
sniffdog comment fc_9a1c "@priya can you check the heap dump?"
sniffdog watch shop/checkout-api           # or shop/* or checkout-api
sniffdog verify fix.html                   # check a receipt someone sent you, offline
```

**Fix receipts** (`backend/harness/receipts.py`) are the report *and* the audit / CAB record:
the story (incident, hypothesis, change, approver), the proof (evidence level, treatment-vs-control
effect with confidence bounds, timeline chart, caveats), the outcome (rollbacks or promotion) and
how this fix class has done before. Every string is **secret-redacted before hashing** (tokens,
keys, passwords, credentialed URLs, private keys). Receipts are sealed when a fix reaches a
verdict, hashed over canonical JSON and **chained** (`sha256(prev + content)`), so editing or
deleting any receipt breaks `sniffdog verify`; set `SNIFFDOG_RECEIPT_KEY` to HMAC-sign them too.
HTML reports embed the receipt, so the file someone forwards verifies on its own.

**Solo or team.** With no setup, the CLI runs in-process against the local fix memory (approved
canaries run in the CLI process). On the Team plan, install the add-on, log in with your invite, and bring
people on from the terminal:

```bash
sniffdog team install                    # Sniffdog Team, signed, from the same release as the CLI
sniffdog login sdi_...                   # the invite you were sent (one from Sniffdog works once)
sniffdog team add priya -n shop          # prints the one line priya pastes: sniffdog login sdi_...
sniffdog team list                       # who is on the team, what they see, when access runs out
sniffdog team remove priya               # her access stops at once (team reissue lets her back)
```

An invite (`sdi_...`) carries the team's address and the person's own token (or, from Sniffdog, a one-time
code): send it privately. `sniffdog team sent` shows everything your machine sent to the team service.
`sniffdog whoami` and `sniffdog doctor` say whether you are on a team and in sync.

On a team, the CLI's history is shared too: every `try`, `tune` and `sandbox` entry reaches the server,
so `sniffdog brief` and `brief --timeline` tell the team's story ("12 min before the first crash:
env POOL_SIZE 10 -> 40 (sniffdog try ch_ab3k9z by @priya)"), and a change on an undo timer can be kept
or undone from any teammate's terminal (`sniffdog try keep ch_...`, with their own cluster access).
Entries are written locally first; when the server is down they wait and go with the next command, so
nothing is lost and no command waits more than a moment. What you did before logging in stays on your
machine. Namespace limits apply here too: someone limited to `shop` never sees other namespaces' history
or changes.

Approvals through the team server record the **authenticated** user as approver. Users limited to
some namespaces never see fixes, receipts or inbox items for others (a hidden fix is
indistinguishable from a missing one). Inbox items are also sent to `team_inbox` webhooks
(Slack, etc.). API: `/api/team/{me,users,fixes,fixes/{id}/{report,share,comments,assign,review},inbox,watch,receipts/verify,journal,changes}`.

### Storage: SQLite solo, Postgres for teams

| Mode | Store | Setup |
|---|---|---|
| solo / `sniffdog` CLI | SQLite files (WAL mode, so a server and a CLI can share one) | none |
| team server | **any Postgres**: RDS, Cloud SQL, Supabase, Neon, CloudNativePG in-cluster | `SNIFFDOG_DATABASE_URL=postgresql://...` |

One URL configures fix memory, the workspace (users, inbox, receipt ledger), LangGraph checkpoints and
the app's review tables; `SNIFFDOG_MEMORY_DB` / `SNIFFDOG_CHECKPOINT_DB` override per store. Plain
Postgres only, no provider-specific features (row-level-security-as-auth, realtime, hosted auth), so
self-hosted and air-gapped installs work the same. The SQL is written once in the subset both engines
accept (`backend/harness/db.py`); multi-step writes are real transactions with row locks, and receipt
issuance holds a Postgres advisory lock so two servers can never both append receipt #N. No
server-side prepared statements, so transaction-pooling proxies (PgBouncer, Supabase/Neon poolers) work.
`tests/test_postgres_parity.py` runs memory, workspace, ledger and a causal canary against SQLite and
real PostgreSQL 17 (PGlite, no Docker needed).

### GitOps: proven fixes become pull requests

A `kubectl` hotfix in an Argo CD-managed cluster is reverted by self-heal within minutes, or
silently undone by the next sync. With `.sniffdog/gitops.yaml`, Sniffdog keeps Git the source of truth:

```yaml
repo: https://github.com/acme/deploy.git
base_branch: main
workloads:
  shop/checkout-api: {file: apps/checkout/values-prod.yaml, format: helm-values}  # replicaCount, resources.limits.memory
  shop/*:            {file: k8s/shop/{deployment}.yaml, format: manifest}
```

1. Before a fix is promoted to the real workload, self-heal is **paused on that one Application**
   (annotated `sniffdog.io/paused-self-heal: <contract>`). If it cannot be paused, the change is
   **blocked**, because Argo would revert it mid-verification.
2. A confirmed fix writes the **live, verified** values (replicas, memory limit) into the file,
   edited in place with comments and formatting preserved, and opens a PR (`SNIFFDOG_GITHUB_TOKEN`;
   without a token the branch is pushed for a human to open). The PR body carries the Git-vs-live
   table and the sealed receipt with its chain hash.
3. Refuted or rolled back: self-heal is restored at once; no PR.
4. The server follows open PRs (`SNIFFDOG_GITOPS_SYNC_SECONDS`, default 300; or `sniffdog gitops sync`):
   merged restores self-heal; closed restores it and warns that Argo will revert the live change.
   Self-heal is only ever restored by the contract that paused it.

Restarts are not declarative and need no PR. RBAC: `get`/`patch` on `applications.argoproj.io` in
the Argo CD namespace (`SNIFFDOG_ARGOCD_NAMESPACE`, default `argocd`); `SNIFFDOG_ARGOCD=off` disables it.

### Causal canary: proof, not correlation

A before/after check cannot tell "the fix worked" from "traffic dropped at 3am", an upstream
recovering, or a cache warming. Before touching the real workload, Sniffdog runs splittable
fixes as a **controlled experiment** (`backend/harness/causal.py`):

| Fix | Treatment arm | Control arm |
|---|---|---|
| pod-template change (e.g. memory limit) | fresh clone **with** the change | fresh clone **without** it (fresh vs fresh, so "just restarted" cannot pass for "fixed") |
| restart | fresh clone of the unchanged template | the untouched existing pods ("fresh vs aged" *is* the hypothesis) |
| capacity change (scale) | - | not splittable: before/after, recorded as weaker evidence |

- Arms are clone Deployments behind the **same Service labels**, so they get the same traffic at
  the same time; anything that moves both arms cancels out. This also means the Service sends the arms a
  share of **live** traffic: the treatment arm serves real requests with the unproven change until the test
  ends or a guardrail stops it, and the arms add pods (quota, cost) for the duration. They carry `sniffdog.io/arm` /
  `sniffdog.io/contract` labels, deterministic names (found and removed even after a crash), and
  never the original's metadata labels (Argo CD will not adopt or prune them).
- **The original Deployment is untouched until the fix is proven.** Refuted or harmful fixes
  just delete the arms. A causally confirmed fix is promoted to the real workload and then
  checked before/after as usual; the verdict carries both stages and the evidence level `causal`.
- The test is a **sequential test using a confidence sequence** (normal mixture) on treatment-minus-control,
  so it can be checked continuously as data arrives, with the variance estimated from the data and a long-run
  correction for the autocorrelation of polled, `rate()`-smoothed metrics. Measured by simulation
  (`tests/test_causal.py`), with a verdict taken at every batch: false confirmations stay within the 5% budget
  for autocorrelation up to 0.9 (an i.i.d. test gave 13-23% at 0.6-0.8); a real 22% effect is confirmed 100%
  of the time. That budget has been checked in simulation, not yet on a large set of production incidents,
  and no formal guarantee is claimed.
- `tests/test_causal_canary.py` shows the point: a traffic drop during the observation makes the
  before/after check **confirm a fix that did nothing**; the causal canary refutes it and never
  changes the original Deployment.
- **Clone safety** is a heuristic. A clone runs the real workload, so a queue consumer or job runner would do
  real work twice. Sniffdog refuses to clone a Deployment when no Service routes traffic to it, when only
  headless or metrics/health-only Services select it, when its name, labels or environment look like a queue
  worker, consumer or scheduler, when it mounts a PersistentVolumeClaim, uses `hostNetwork` or binds a
  `hostPort`, or when it has no replicas. Annotate `sniffdog.io/clone-safe: "false"` to forbid it, or `"true"`
  to vouch for a workload that is safe to clone; `SNIFFDOG_CLONE=annotated` copies nothing without the
  annotation. A workload with side effects that looks like a web service can still be cloned, so the approval
  prompt names the workload. If it cannot read Services it assumes unsafe. For an unsafe workload, a fix from
  another agent is blocked, and Sniffdog's own fix falls back to a before/after test that changes the
  Deployment directly after approval, labelled before/after.
- Honesty rules: no per-arm telemetry, an expectation on another workload, or arms rejected by
  server-side dry-run all fall back to before/after *with the reason stated*. A metric the change
  moves by construction (memory as % of a limit the fix raises) is confirmed with a caveat.
- Needs Prometheus (the one in the cluster, found automatically, or `SNIFFDOG_PROMETHEUS_URL`) for per-arm
  metrics, and RBAC to `create`/`delete`
  Deployments and `get` `deployments/status` in the target namespaces. `SNIFFDOG_CAUSAL_CANARY=off`
  disables it; `SNIFFDOG_CAUSAL_REPLICAS` sets pods per arm (default 1). Prior art for canary
  statistics: Kayenta (Spinnaker), Argo Rollouts analysis, Flagger, all for *deployments*; here
  the same rigor judges *incident fixes* and its verdicts feed fix memory, autonomy and training.

### Your stack: Prometheus as the judge, MCP out

**Prometheus verifies every contract.** With nothing configured, Sniffdog looks for the Prometheus service
in the connected cluster (kube-prometheus-stack, the prometheus chart, kube-prometheus) and reads it through
the API server's service proxy. Set `SNIFFDOG_PROMETHEUS_URL` (and `SNIFFDOG_PROMETHEUS_TOKEN` if needed) to
use another one. Kubernetes workloads (`k8s/<namespace>/<deployment>`)
are then read with PromQL: defaults cover kube-prometheus-stack (memory % of limit, CPU % of
limit, CFS throttling, restarts, readiness, available replicas) and the common
`http_requests_total` / `http_request_duration_seconds` conventions (error rate, RPS, p99).
Override or add queries with a JSON file in `SNIFFDOG_PROM_QUERIES`. Missing, stale, NaN or
ambiguous (multi-series) results are *no data*, so a broken scrape can never confirm a fix, and
the model is only offered metrics that currently return data.

Alertmanager incidents arrive through the team server (paid plan).

**Claude Code plugin.** `integrations/claude-code/` is a plugin and its own marketplace. It brings
the referee tools (`sniffdog mcp`), the skills `/sniffdog:prove-fix`, `/sniffdog:verdict`,
`/sniffdog:scorecard` and `/sniffdog:setup`, and a guard (`sniffdog-guard`, a PreToolUse hook) that
catches kubectl, oc and helm write commands run from Claude's shell (including inside `timeout`, `xargs`,
`watch`, a subshell or `sh -c`). It is a safety net, not a security boundary: it cannot see changes made
through scripts, other tools or API calls, and read commands such as `kubectl get secret` pass. Give the
agent a read-only kubeconfig for the real limit. Fixes the referee can test are sent
to `submit_fix` with the arguments filled in; anything else asks the person first. Try it locally
with `claude --plugin-dir integrations/claude-code`; check it with `claude plugin validate
integrations/claude-code --strict`.

**MCP: Sniffdog inside Cursor, VS Code, Windsurf and other agents.** Add `sniffdog mcp` as an MCP server:

```bash
claude mcp add sniffdog -- sniffdog mcp
```

Agents can submit fixes and read verdicts. The tools have no approve or promote operation.

### Operational notes

- **Tracing.** LangSmith tracing of model calls works through LangChain's standard
  `LANGSMITH_TRACING` switch and is **off** by default; enabling it sends incident data to
  LangSmith.
- **Kubernetes executor.** Server-side dry-run before applying. Validated against a real
  `kind` cluster (Kubernetes v1.35): dry-run is inert, memory/scale patches apply and roll back,
  and confirmed / refuted / aborted canaries behave on the live Deployment
  (`tests/integration/test_k8s_cluster.py`; skipped when no cluster is reachable). It has not been
  run against a managed cloud cluster or under production RBAC - do that on staging first.

---

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `SNIFFDOG_KUBECTL_IMAGE` | `registry.k8s.io/kubectl:<cluster version>` | image the `try` undo timer runs |
| `SNIFFDOG_SLACK_WEBHOOK` | — | incoming webhook for `sniffdog brief --slack env` |
| `SNIFFDOG_PROMETHEUS` | — | `off`: `try`, `brief` and `tune` do not look for Prometheus |
| `SNIFFDOG_PROACTIVE` | `observe` | proactive investigation: `off`, `observe` (record only), `auto` (`SNIFFDOG_AUTO_FIX=true` still means `auto`) |
| `SNIFFDOG_LEARN` | `on` | `off`: keep no cases and learn nothing in the background |
| `SNIFFDOG_EVOLVE_SHARE` | `0.10` | share of `budget_usd` that background learning may spend a day |
| `SNIFFDOG_IMPROVER_MODEL` | first model of the chain | the model that proposes lessons |
| `SNIFFDOG_MODEL_PROMPTS` | `on` | `off`: no per-model instruction overlays |
| `SNIFFDOG_PLAYBOOK` | `auto` | the triage playbook: `auto` for small local models, `on`, `off` |

---

## Development

```bash
pip install -e ".[dev]"
pytest                      # unit tests; cluster tests in tests/integration skip when no cluster is reachable
```

| Folder | What it is |
| --- | --- |
| `sniffdog/` | the CLI, agent, guard, MCP server and learning |
| `backend/harness/` | fix contracts, policy, executors, the causal test, receipts, GitOps |
| `integrations/claude-code/` | the Claude Code plugin |
| `sniffdog-landing/` | sniffdog.dev and the installers |
| `release/` | builds the signed release |
| `tests/` | the test suite |

## Open source and the paid plan

Everything in this repository is open source: investigation, fix testing, the guard, the MCP server and plugin,
local memory and receipts, GitOps, two-way Slack from your own machine, and the team commands.

The paid team plan covers what runs on a server we operate or license: shared fix history and the agent
scorecard across a team, approvals and audit records in one place. It is in early access and pricing has not been
announced: https://sniffdog.dev/pricing.

## Contributing

Issues and pull requests are welcome. Contributions are accepted under the Apache-2.0 license (section 5 of
the license). Report security problems to hello@sniffdog.dev before telling anyone else.

## License

[Apache-2.0](LICENSE). Third-party components keep their own licenses: see `THIRD_PARTY_NOTICES`. The Sniffdog
name and logo are not covered by the license (section 6): a modified version needs its own name.
