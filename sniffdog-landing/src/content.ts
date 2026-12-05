/** Copy shared by the pages and the pre-render step (which turns the FAQ into structured data). */

export const SITE = 'https://sniffdog.dev';
export const VERSION = '0.2.3';
export const PLUGIN_REPO = 'https://github.com/sniffdog-dev/sniffdog_plugin';
export const SOURCE_REPO = 'https://github.com/sniffdog-dev/SniffDog';

/** The Team plan. The terms promise the price is on the pricing page at least 30 days before any charge. */
export const TEAM_PRICE = { monthly: 199, yearly: 1990, people: 10, extraPerson: 15, trialDays: 14 };
// The day subscriptions open: the site's deploy date plus 30 days. Set it before deploying a price change.
export const CHECKOUT_FROM = '2027-01-04';
// Paddle (the seller of record), live account. The client token is public by design. The pricing page shows the
// checkout only from CHECKOUT_FROM (checked in the visitor's browser); before that it offers a free trial.
export const PADDLE = {
  clientToken: 'live_0b922b9964c61c3b6b8034332e9',
  monthlyPriceId: 'pri_01m935zmeev06dp7a8g880mcfk',
  yearlyPriceId: 'pri_01m935zmsf07b56exrxnh9bnjw',
  environment: 'production' as 'production' | 'sandbox',
};

export const INSTALL_UNIX = 'curl -fsSL https://sniffdog.dev/install.sh | sh';
export const INSTALL_WINDOWS = 'irm https://sniffdog.dev/install.ps1 | iex';
export const PLUGIN_INSTALL = '/plugin marketplace add sniffdog-dev/sniffdog_plugin\n/plugin install sniffdog@sniffdog';

export const FAQ: Array<{ q: string; a: string }> = [
  {
    q: 'What is an AI SRE agent?',
    a: 'An AI SRE agent investigates production incidents the way a site reliability engineer would: it reads alerts, logs, events and metrics, identifies a likely cause and proposes a fix. Sniffdog adds a verification step that most agents skip. Where a workload can be safely copied, a proposed fix is tested against an unchanged control copy of it, and the original Deployment is not changed until the fix is proven and approved.',
  },
  {
    q: 'How do I install Sniffdog?',
    a: 'On macOS and Linux, run curl -fsSL https://sniffdog.dev/install.sh | sh. On Windows, run irm https://sniffdog.dev/install.ps1 | iex in PowerShell. The installer downloads the build for your platform, verifies the release signature and the build’s SHA-256 checksum, and adds sniffdog to your PATH. Run sniffdog to start. The first run asks for a model API key and offers to register your email, which is optional.',
  },
  {
    q: 'How do I use Sniffdog with Claude Code, Cursor or another AI agent?',
    a: 'In Claude Code, run /plugin marketplace add sniffdog-dev/sniffdog_plugin and then /plugin install sniffdog@sniffdog. Cursor, VS Code, Windsurf and other MCP clients add sniffdog mcp as an MCP server. Custom agents submit fixes with sniffdog referee submit. Agents can submit fixes and read verdicts. The MCP tools have no approve or promote operation, the approval commands need a person at a terminal, and the Claude Code plugin blocks Claude from running them.',
  },
  {
    q: 'How is this different from canary deployments with Argo Rollouts or Flagger?',
    a: 'Progressive delivery tools verify a new release as it rolls out to production traffic. Sniffdog verifies a remediation, such as a memory limit, an environment variable or an image rollback, during an incident. It runs the fix on a separate copy of the workload next to an unchanged control copy. The original Deployment is not changed until the fix is proven and approved, but the test copies receive a share of live traffic while the test runs.',
  },
  {
    q: 'Does Sniffdog change my cluster without approval?',
    a: 'No. Investigation is read-only by design: its tools only list and read pods, Deployments, events, logs and metrics, never Secrets or environment values. Access itself is governed by the kubeconfig you provide, and running a test also requires permission to create and delete Deployments. Starting a test and applying a fix each require approval from a person. Automatic remediation is off by default and can only be enabled per fix type after a track record of proven fixes.',
  },
  {
    q: 'Do the test copies receive real traffic, and which fixes can be tested this way?',
    a: 'Yes. Test copies carry the workload’s pod labels, so the Service sends them a share of live traffic alongside the original pods. The copy with the fix serves real requests with the unproven change until the test ends or a guardrail stops it, and the copies add pods (quota and cost) for the duration. The original Deployment is not changed until a proven fix is promoted. Only changes to one Deployment’s containers that a Service routes traffic to can be tested on a copy: image, environment variables, resources and restarts. Capacity (scaling) changes cannot be split between copies and are never copied. StatefulSets and DaemonSets are not supported. If a workload fails the clone-safety check or has no per-workload metrics, a fix submitted by another agent is blocked. Sniffdog’s own proposed fix falls back to a before/after test that changes the Deployment directly after your approval, and the verdict is labelled before/after, not proven against a control.',
  },
  {
    q: 'Which metrics does it need?',
    a: 'Sniffdog reads Prometheus. If no URL is configured, it finds the Prometheus service in your cluster and queries it through the Kubernetes API server with your existing credentials. The default queries cover kube-prometheus-stack: memory and CPU as a share of the limit, CPU throttling, restarts, readiness and replicas, plus error rate and p99 latency from standard HTTP metrics. Without metrics, a fix is held rather than applied unverified.',
  },
  {
    q: 'Which language models does it support?',
    a: 'Anthropic, OpenAI, Groq, Google Gemini and OpenRouter, which gives access to many more models with one key. You provide your own API key, which is stored in your operating system keychain, or in a file only your user can read where there is no keychain. You can configure fallback providers, and every answer shows its token usage and cost.',
  },
  {
    q: 'Does it remember previous incidents?',
    a: 'Yes. Fix memory records every fix and its verdict, so a recurring incident starts from what worked before. Notes store facts you give the agent, such as service owners, production namespaces or maintenance windows. Notes are scoped per cluster, secrets are redacted before they are saved, and you can review or delete them with sniffdog memory.',
  },
  {
    q: 'Where is my data stored?',
    a: 'Fix history, receipts and notes stay on your machine. Nothing about your cluster is sent to Sniffdog, unless your team uses the Team plan: then fix records, comments and history are shared through our hosted service, with the values a fix changes encrypted by a key only your team holds. The model provider you configure (Anthropic, OpenAI, Groq, Google, OpenRouter or your own endpoint) receives your questions and the context the agent reads to answer them: pod logs with secrets redacted and output truncated, events, metric query results and saved notes. Sniffdog itself receives usage statistics, such as the version and counts of sessions and fixes, and your email only if you choose to register. Turn statistics off with SNIFFDOG_TELEMETRY=off, and run sniffdog unregister to delete both. See the privacy policy at sniffdog.dev/privacy.',
  },
  {
    q: 'How much does Sniffdog cost?',
    a: 'Sniffdog is open source under Apache-2.0 and free to use, including for commercial work on production clusters. The Team plan, a hosted service that shares fix history, approvals and receipts across a team, is $199 a month for 10 people; you are never charged automatically. You pay your model provider directly for the tokens you use.',
  },
  {
    q: 'Is Sniffdog open source?',
    a: 'Yes. The CLI, fix verification, safety guard, MCP server and Claude Code plugin are open source under Apache-2.0 at github.com/sniffdog-dev/SniffDog. The Team plan’s add-on (sniffdog team install) and its hosted service are closed source; instead of asking you to trust them, they show their work: sniffdog team sent lists every request your machine sent and what it carried, and our staff can read your team’s records only through a request your admin approves with a passkey, read-only and logged.',
  },
];

export const PRICING_FAQ: Array<{ q: string; a: string }> = [
  {
    q: 'Is Sniffdog really free?',
    a: 'Yes. The open-source product is free under Apache-2.0, for any number of clusters, users and fixes, including commercial use on production systems. Registering an email is optional, and there is no card to enter.',
  },
  {
    q: 'What is in the Team plan, and what does it cost?',
    a: '$199 a month, or $1,990 a year, for 10 people; each extra person is $15 a month, and agent keys are free. It is a hosted service that keeps your team’s fixes, verdicts, receipts, comments and history in one place, lets a teammate approve and run a fix someone else proposed with their own cluster access, and teaches each person’s planner from the whole team’s verdicts. The values a fix changes are encrypted with a key only your team holds. Every Team plan starts with a free 14-day trial without a card.',
  },
  {
    q: 'Will the free features become paid?',
    a: 'What has been released under Apache-2.0 stays available under it. A license already granted for a release is not withdrawn.',
  },
  {
    q: 'Will I be charged without agreeing?',
    a: 'No. Sniffdog never bills you automatically. Using a paid plan requires you to choose it.',
  },
  {
    q: 'What about the cost of the language model?',
    a: 'You use your own API key and pay your model provider directly. Sniffdog does not add a margin. Every answer shows its token usage and cost, and you can set a per-session budget with sniffdog setup --budget.',
  },
  {
    q: 'Can I use and modify Sniffdog at work?',
    a: 'Yes. Apache-2.0 allows commercial use, modification and redistribution under its conditions. It does not grant rights to the Sniffdog name or logo.',
  },
];

export type Feature = { id: string; title: string; lead: string; points: string[]; link?: [string, string]; code?: [string, string] };

export const FEATURES: Feature[] = [
  {
    id: 'investigation',
    title: 'Incident investigation',
    lead: 'Describe a symptom or paste an alert. Sniffdog reads your cluster with read-only access and explains what is wrong, with the evidence.',
    points: [
      'Reads pods, Deployments, events and logs, including the logs of a crashed container, and queries Prometheus',
      'Hands deep dives to a dedicated read-only investigator, so the main session stays focused',
      'Quotes the specific log line, event or metric each conclusion relies on',
      'Streams its answer as it writes, and shows each step as the command you would have typed',
      'Saves every session so you can resume it later with sniffdog chat --resume',
    ],
    link: ['/docs/install#investigate', 'Run your first investigation'],
  },
  {
    id: 'verification',
    title: 'Fix verification against a control',
    lead: 'Where a workload can be copied, a fix is tested on a copy next to an unchanged copy, under the same traffic, before the original Deployment is changed.',
    points: [
      'Separates the effect of the fix from traffic changes, cache warm-up and upstream recovery',
      'Uses a sequential test with a confidence sequence, so results can be checked continuously as data arrives. Variance is estimated from the data, with a correction for autocorrelated samples',
      'Returns a clear verdict with the measured effect and its 95% interval. The 5% error budget has been checked in simulation, not yet on a large set of production incidents',
      'Stops the test as soon as a guardrail metric such as error rate, p99 latency or restarts degrades',
      'Test copies carry the workload’s pod labels, so the Service sends them a share of live traffic. The copy with the fix serves real requests until the test ends or a guardrail stops it',
      'Refuses to copy a workload that looks unsafe to copy, and says why. This is a heuristic: see How verification works for what it checks',
      'Tests changes to one Deployment’s containers (image, environment, resources, restart). Capacity changes are not copied, and only Deployments are supported',
    ],
    link: ['/docs/verification', 'How verification works'],
  },
  {
    id: 'planning',
    title: 'Testable fix proposals',
    lead: 'Fixes are proposed as contracts that can fail: the change, the metric it should move, by how much and by when, and when to stop.',
    points: [
      'Ranks proposals using fixes that worked on similar incidents, built-in runbooks and the model',
      'Runs a server-side dry run of the change and of its rollback before anything is applied',
      'Limits changes to the workload linked to the incident, with caps on change size and no scale-downs',
      'Rolls a fix back automatically when its prediction fails or a guardrail trips',
      'Holds a change it cannot measure instead of applying it unverified',
    ],
  },
  {
    id: 'tracking',
    title: 'Fix tracking and receipts',
    lead: 'Every fix has a lifecycle and a record of why it was made, what it predicted and what actually happened.',
    points: [
      'A fix tracker in the terminal: proposed, awaiting approval, running, confirmed, refuted, aborted or rejected',
      'Filters by status, approver, service and time with sniffdog fixes',
      'A tamper-evident receipt for each fix, chained in a ledger, with the prediction, the measurement and the approver',
      'Exports receipts as HTML, Markdown or JSON, ready to attach to a change review',
      'Verifies a receipt someone sent you, offline, with sniffdog verify',
    ],
    code: ['Terminal', 'sniffdog fixes --status confirmed --since 7d\nsniffdog report fc_9a1c -o fix.html\nsniffdog verify fix.html'],
  },
  {
    id: 'memory',
    title: 'Memory',
    lead: 'Sniffdog remembers what worked, and what you told it about your systems.',
    points: [
      'Fix memory: every fix and its verdict, recalled when a similar incident happens again',
      'Fixes that failed repeatedly on similar incidents are no longer suggested',
      'Notes: owners, production namespaces, maintenance windows and other facts you mention once',
      'Notes are scoped to each cluster and loaded at the start of every session',
      'Secrets are redacted before a note is saved. Notes are stored on your machine and are sent to your model provider when they are loaded into a session',
    ],
    link: ['/docs/memory', 'Read about memory'],
  },
  {
    id: 'agents',
    title: 'Verification for other AI agents',
    lead: 'Claude Code, Cursor and your own agents can submit the fixes they want to make. Sniffdog tests them and keeps score.',
    points: [
      'A Claude Code plugin that routes Claude’s fixes to verification and flags kubectl and Helm write commands run from Claude’s shell. It is a safety net, not a security boundary',
      'An MCP server for Cursor, VS Code, Windsurf and any other MCP client',
      'A JSON format and CLI for scripts and incident bots',
      'A scorecard of each agent’s proven, not proven and made-worse fixes',
      'Agents can submit and read verdicts. The MCP tools have no approve operation, the approval commands need a person at a terminal, and the plugin blocks Claude from running them',
    ],
    code: ['Claude Code', PLUGIN_INSTALL],
    link: ['/docs/claude-code', 'Set up the Claude Code plugin'],
  },
  {
    id: 'gitops',
    title: 'GitOps delivery',
    lead: 'In clusters managed from Git, a proven fix becomes a pull request instead of a change Argo CD would revert.',
    points: [
      'Prepares each fix on its own branch, and pushes nothing until the fix is proven',
      'Edits Helm values and manifests in place, preserving comments and formatting',
      'Opens the pull request with the change and its receipt',
      'Pauses Argo CD self-heal for the affected application before a proven fix is promoted, and restores it afterwards',
      'Blocks the promotion if self-heal cannot be paused, rather than letting Argo CD undo the change',
    ],
    link: ['/docs/verification#gitops', 'Git and Argo CD'],
  },
  {
    id: 'models',
    title: 'Your choice of model, with cost controls',
    lead: 'Bring your own key from Anthropic, OpenAI, Groq, Google or OpenRouter, and keep spending visible.',
    points: [
      'Paste a key and Sniffdog identifies the provider and checks it with one real request',
      'Keys are stored in your operating system keychain. Where there is none (headless Linux, containers), they are stored in ~/.sniffdog/llm.json, readable only by your user',
      'Add fallback providers: when one is down, rate limited or out of credit, Sniffdog switches and tells you',
      'Every answer shows its token usage and cost, and a session budget stops a runaway loop',
      'Set your own prices for models with negotiated rates',
    ],
    link: ['/docs/cli#start', 'Model commands'],
  },
  {
    id: 'setup',
    title: 'Fast setup and clear diagnostics',
    lead: 'From install to first investigation in minutes, with plain answers when something is not connected.',
    points: [
      'One-line install for macOS, Linux and Windows; every release is signed and the installer checks the signature',
      'Uses your current kubeconfig context; no agent to deploy in the cluster',
      'Finds the cluster’s Prometheus automatically and reads it through the Kubernetes API server, with no port-forward',
      'sniffdog doctor checks the model, the cluster, your permissions and the metrics, and states the fix for each problem',
      'Errors are one sentence with the next step, not a stack trace',
    ],
    code: ['Terminal', 'sniffdog doctor'],
  },
  {
    id: 'automation',
    title: 'Automation',
    lead: 'Use Sniffdog from scripts, runbooks and CI without a person at the keyboard.',
    points: [
      'sniffdog ask answers one question non-interactively, with --json output for scripts',
      'In headless runs every change is rejected and reported, so a person can approve it later',
      'Fix lists, fix details, the inbox and the doctor support --json',
      'Fix submissions from scripts use the same JSON format as AI agents',
    ],
    code: ['Terminal', 'sniffdog ask "Why is checkout restarting in shop?" --json'],
  },
];

export const GUIDES: Array<{ path: string; title: string; summary: string }> = [
  {
    path: '/guides/what-is-an-ai-sre-agent',
    title: 'What is an AI SRE agent?',
    summary: 'What AI SRE agents do, where they go wrong, and what to require before you let one near production.',
  },
  {
    path: '/guides/verify-kubernetes-fix',
    title: 'How to verify that a Kubernetes fix worked',
    summary: 'Why before-and-after checks mislead, and how to test a fix against an unchanged control copy instead.',
  },
  {
    path: '/guides/claude-code-kubernetes',
    title: 'Using Claude Code with Kubernetes safely',
    summary: 'Read-only access, guarding kubectl and Helm commands, dry runs, and verifying fixes before they reach production.',
  },
];
