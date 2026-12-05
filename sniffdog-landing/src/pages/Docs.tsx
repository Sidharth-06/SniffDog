import type { ReactNode } from 'react';
import { DocsLayout } from '../components/Layout';
import { Code } from '../components/ui';
import { INSTALL_UNIX, INSTALL_WINDOWS, PLUGIN_INSTALL, PLUGIN_REPO } from '../content';

type Page = { path: string };

function Section({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <section id={id} aria-labelledby={`${id}-h`}>
      <h2 id={`${id}-h`}><a href={`#${id}`} className="anchor">{title}</a></h2>
      {children}
    </section>
  );
}

function Table({ head, rows }: { head: string[]; rows: Array<Array<ReactNode>> }) {
  return (
    <div className="table-wrap">
      <table className="ref">
        <thead><tr>{head.map((h) => <th key={h} scope="col">{h}</th>)}</tr></thead>
        <tbody>{rows.map((r, i) => <tr key={i}>{r.map((c, j) => (j === 0 ? <th key={j} scope="row">{c}</th> : <td key={j}>{c}</td>))}</tr>)}</tbody>
      </table>
    </div>
  );
}

function Next({ links }: { links: Array<[string, string, string]> }) {
  return (
    <nav className="next" aria-label="Next steps">
      {links.map(([href, title, d]) => (
        <a key={href} href={href}><strong>{title}</strong><span>{d}</span></a>
      ))}
    </nav>
  );
}

// ── /docs ─────────────────────────────────────────────────────────────────────

export function DocsHome({ path }: Page) {
  return (
    <DocsLayout path={path} title="Sniffdog documentation"
      lead="Install Sniffdog, connect it to your cluster and your AI agents, and learn how it tests a fix on a control copy.">
      <Next links={[
        ['/docs/install', 'Install and first run', 'Install the CLI on macOS, Linux or Windows and run your first investigation.'],
        ['/docs/claude-code', 'Claude Code plugin', 'Send Claude’s fixes for verification and guard live clusters.'],
        ['/docs/mcp', 'Cursor, VS Code, Codex and more', 'Add Sniffdog as an MCP server in any MCP client.'],
        ['/docs/verification', 'How verification works', 'Control copies, the statistical test, and when Sniffdog falls back.'],
        ['/docs/memory', 'Memory', 'Fix history and the notes the agent keeps between sessions.'],
        ['/docs/cli', 'CLI reference', 'Every command and the environment variables Sniffdog reads.'],
      ]} />
      <p>
        New to AI SRE agents? Start with the guides:{' '}
        <a href="/guides/what-is-an-ai-sre-agent">what an AI SRE agent is</a>,{' '}
        <a href="/guides/verify-kubernetes-fix">how to verify a Kubernetes fix</a> and{' '}
        <a href="/guides/claude-code-kubernetes">using Claude Code with Kubernetes safely</a>.
      </p>
      <Section id="requirements" title="Requirements">
        <ul>
          <li>macOS (Apple Silicon or Intel), Linux (x86-64 or ARM64) or Windows (x86-64).</li>
          <li>Access to a Kubernetes cluster through <code>kubectl</code>.</li>
          <li>Prometheus in the cluster to measure fixes. kube-prometheus-stack works without configuration.</li>
          <li>An API key from Anthropic, OpenAI, Groq, Google or OpenRouter. The Claude Code plugin does not need
            a key.</li>
        </ul>
      </Section>
    </DocsLayout>
  );
}

// ── /docs/install ─────────────────────────────────────────────────────────────

export function InstallDoc({ path }: Page) {
  return (
    <DocsLayout path={path} title="Install and first run"
      lead="Install the Sniffdog CLI with one command, connect a model and run your first investigation. It takes about five minutes.">
      <Section id="install" title="1. Install the CLI">
        <p>Run the installer for your operating system:</p>
        <Code label="macOS and Linux" code={INSTALL_UNIX} />
        <Code label="Windows (PowerShell)" code={INSTALL_WINDOWS} />
        <p>
          The installer downloads the build for your platform from the release page, verifies the release signature and the build’s SHA-256 checksum,
          and adds <code>sniffdog</code> and <code>sniffdog-guard</code> to your PATH. Anything else Sniffdog needs to
          run is installed alongside it, isolated from the rest of your system. Run the same command again to update.
        </p>
        <Code label="Check the installation" code="sniffdog --version" />
      </Section>
      <Section id="first-run" title="2. Connect a model">
        <p>
          Run <code>sniffdog</code>. On the first interactive run it offers optional email registration, which you can
          skip, then asks for an API key. It identifies the provider from the key and confirms it works with a single
          test request. Keys are stored in your operating system keychain. On machines
          without one, such as headless Linux or containers, they are stored in <code>~/.sniffdog/llm.json</code>,
          readable only by your user. Keys are never sent to us, only to the provider they belong to.
        </p>
        <p>
          Registration is not asked for when <code>SNIFFDOG_TELEMETRY=off</code> or <code>DO_NOT_TRACK=1</code> is set, in
          CI, or without a terminal. Run <code>sniffdog register</code> to register later, and{' '}
          <code>sniffdog unregister</code> to delete your email and this install’s usage records from Sniffdog, and the
          registration from your machine.
        </p>
        <Code label="Terminal" code="sniffdog" />
        <p>
          If a provider key is already set in your environment, such as <code>ANTHROPIC_API_KEY</code> or{' '}
          <code>OPENAI_API_KEY</code>, Sniffdog uses it without asking. To add a fallback provider for outages, run{' '}
          <code>sniffdog setup</code> again with a second key.
        </p>
      </Section>
      <Section id="connect" title="3. Check the connection">
        <p>
          Sniffdog uses your current kubeconfig context. It finds the Prometheus service in the cluster and queries it
          through the Kubernetes API server with your existing credentials, so you do not need to set up a port-forward.
          Run the doctor to confirm everything is connected:
        </p>
        <Code label="Terminal" code="sniffdog doctor" />
        <p>
          The doctor checks the model key, the cluster, the permissions of your account and the available metrics,
          and states the action needed for anything that fails. If your Prometheus runs outside the cluster, set{' '}
          <code>SNIFFDOG_PROMETHEUS_URL</code>.
        </p>
      </Section>
      <Section id="investigate" title="4. Investigate an incident">
        <p>
          <code>sniffdog</code> opens the home screen: what died and why, changes on an undo timer, fixes, your inbox
          and your team, with the next step one key away. Press <code>c</code> there (or run <code>sniffdog chat</code>)
          to talk to the agent, and describe a symptom or paste an alert:
        </p>
        <Code label="sniffdog" code="Why is checkout restarting in the shop namespace?" />
        <p>
          Investigation is read-only by design: the tools only list and read pods, Deployments, events, logs and
          metrics, and never read Secrets or environment values. Access itself is governed by the kubeconfig you
          provide, and running a test also requires permission to create and delete Deployments. When Sniffdog
          proposes a fix, it shows the change, the predicted effect and the abort conditions, and waits for your approval
          before it starts a test.
        </p>
        <p>
          The context the agent reads to answer you, such as pod logs (with secrets redacted and output truncated),
          events, metric results and saved notes, is sent only to the model provider you configured. Nothing about your cluster is sent to
          Sniffdog.
        </p>
      </Section>
      <Section id="permissions" title="Kubernetes permissions">
        <p>Investigation needs read access. Testing fixes on a copy needs permission to create test copies:</p>
        <Table head={['Task', 'Access']} rows={[
          ['Investigate', <>get and list on pods, deployments, events and services; get on pods/log</>],
          ['Test a fix on a copy', <>create and delete on deployments; get on deployments/status</>],
          ['Pause Argo CD self-heal', <>get and patch on applications.argoproj.io in the Argo CD namespace</>],
        ]} />
      </Section>
      <Section id="uninstall" title="Uninstall">
        <Code label="Terminal" code="uv tool uninstall sniffdog" />
        <p>Your data stays in <code>~/.sniffdog</code>. Delete that folder to remove it.</p>
      </Section>
      <Next links={[
        ['/docs/claude-code', 'Connect Claude Code', 'Verify the fixes Claude makes.'],
        ['/docs/verification', 'How verification works', 'What happens when you approve a test.'],
      ]} />
    </DocsLayout>
  );
}

// ── /docs/claude-code ─────────────────────────────────────────────────────────

export function ClaudeCodeDoc({ path }: Page) {
  return (
    <DocsLayout path={path} title="Claude Code plugin for Kubernetes"
      lead="The Sniffdog plugin sends Claude’s fixes for verification, and flags kubectl and Helm write commands that Claude runs against live clusters.">
      <Section id="install" title="Install">
        <ol>
          <li>Install the Sniffdog CLI (<a href="/docs/install">installation guide</a>).</li>
          <li>In Claude Code, add the marketplace and install the plugin:</li>
        </ol>
        <Code label="Claude Code" code={PLUGIN_INSTALL} />
        <ol start={3}>
          <li>Run <code>/sniffdog:setup</code> to check the cluster connection, your permissions and the metrics.</li>
        </ol>
        <p>
          The plugin does not need a model API key, because Claude performs the investigation. The source is
          published at <a href={PLUGIN_REPO}>{PLUGIN_REPO.replace('https://', '')}</a>.
        </p>
      </Section>
      <Section id="what-it-adds" title="What the plugin adds">
        <Table head={['Feature', 'Description']} rows={[
          [<code>/sniffdog:prove-fix</code>, 'Claude investigates read-only, writes the fix as a container change (image, environment variables or resources), states the metric it should move, and submits it for verification. Claude also follows this workflow on its own when it is about to change a live workload.'],
          [<code>/sniffdog:verdict &lt;id&gt;</code>, 'Shows the result: the verdict, the measured effect with its 95% interval, and any check that could not run.'],
          [<code>/sniffdog:scorecard</code>, 'Shows how each agent’s fixes have performed when tested.'],
          [<code>/sniffdog:setup</code>, 'Runs sniffdog doctor --plugin and explains how to fix anything that is not connected.'],
          ['Cluster guard', 'A hook that inspects the shell commands Claude Code runs and catches kubectl, oc and Helm write commands, including when wrapped in timeout, xargs, watch, a subshell or sh -c, and Claude approving its own fix. Read commands, such as kubectl get secret, and dry runs pass. A change Sniffdog can test is redirected to verification with the submission prepared. Other changes ask for your confirmation. The guard is a safety net, not a security boundary: it cannot see changes made through scripts, other tools or API calls. The boundary is a read-only kubeconfig for the agent (see the safeguards in the Claude Code guide).'],
        ]} />
      </Section>
      <Section id="approvals" title="Approvals stay with you">
        <p>
          Claude can submit fixes and read verdicts. The plugin’s tools have no approve or promote operation. The
          approval commands require a person at a terminal (they refuse to run without one, unless{' '}
          <code>SNIFFDOG_UNATTENDED_APPROVE=1</code> is set deliberately), and the guard blocks Claude from running them.
          You approve both from your terminal:
        </p>
        <Code label="Terminal" code={'sniffdog referee approve <id>    # run the test on a copy; your deployment is not changed\nsniffdog referee promote <id>    # apply a proven fix, or open its pull request'} />
      </Section>
      <Section id="options" title="Options">
        <p>Open <code>/plugin</code>, select sniffdog, then Configure.</p>
        <Table head={['Option', 'Default', 'Description']} rows={[
          ['Cluster guard', <code>auto</code>, <><code>auto</code>: testable fixes go to verification and other changes ask you. <code>block</code>: stop every change. <code>ask</code>: always ask. <code>off</code>: no guard.</>],
          ['Agent name', <code>claude</code>, 'The name Claude’s fixes are recorded under on the scorecard.'],
          ['Team server URL', 'blank', 'Leave blank to keep Claude’s records on this machine. On the Team plan, your team’s address, to share them.'],
          ['Team agent key', 'blank', 'On the Team plan, the key from sniffdog referee connect claude. Stored in your keychain.'],
        ]} />
      </Section>
      <Section id="scope" title="Supported changes">
        <p>
          Sniffdog can test changes to the containers of a single Deployment: the image, environment variables, and
          resource limits and requests. For other changes, such as ConfigMaps, Services or scaling, it reports that the
          change cannot be tested on a copy, and you decide how to roll it out.
        </p>
      </Section>
      <Next links={[
        ['/docs/mcp', 'Other MCP clients', 'Cursor, VS Code, Windsurf, Codex, Gemini CLI, Cline and Zed.'],
        ['/docs/verification', 'How verification works', 'What a verdict means.'],
      ]} />
    </DocsLayout>
  );
}

// ── /docs/mcp ─────────────────────────────────────────────────────────────────

const CURSOR = `{
  "mcpServers": {
    "sniffdog": { "command": "sniffdog", "args": ["mcp", "--agent", "cursor"] }
  }
}`;
const VSCODE = `{
  "servers": {
    "sniffdog": { "type": "stdio", "command": "sniffdog", "args": ["mcp", "--agent", "copilot"] }
  }
}`;
const WINDSURF = `{
  "mcpServers": {
    "sniffdog": { "command": "sniffdog", "args": ["mcp", "--agent", "windsurf"] }
  }
}`;
const CODEX = 'codex mcp add sniffdog -- sniffdog mcp --agent codex';
const GEMINI = 'gemini mcp add sniffdog sniffdog mcp --agent gemini';
const CLINE = `{
  "mcpServers": {
    "sniffdog": { "command": "sniffdog", "args": ["mcp", "--agent", "cline"] }
  }
}`;
const ZED = `{
  "context_servers": {
    "sniffdog": { "command": "sniffdog", "args": ["mcp", "--agent", "zed"], "env": {} }
  }
}`;
const TEAM = `{
  "mcpServers": {
    "sniffdog": {
      "command": "sniffdog",
      "args": ["mcp", "--agent", "cursor"],
      "env": { "SNIFFDOG_SERVER_URL": "https://team.sniffdog.dev/t/<your team>", "SNIFFDOG_AGENT_KEY": "<agent key>" }
    }
  }
}`;

export function McpDoc({ path }: Page) {
  return (
    <DocsLayout path={path} title="Kubernetes MCP server for Cursor, VS Code, Codex, Gemini CLI and more"
      lead="Sniffdog includes an MCP server, so any MCP client can submit fixes for verification and read the results.">
      <Section id="setup" title="Add the server">
        <p>
          Install the Sniffdog CLI first (<a href="/docs/install">installation guide</a>), then add the server to your
          client’s MCP configuration. The value after <code>--agent</code> is the name the client’s fixes are recorded
          under on the scorecard.
        </p>
        <Code label="Cursor: ~/.cursor/mcp.json" code={CURSOR} />
        <Code label="VS Code: .vscode/mcp.json" code={VSCODE} />
        <Code label="Windsurf: ~/.codeium/windsurf/mcp_config.json" code={WINDSURF} />
        <Code label="OpenAI Codex CLI (writes ~/.codex/config.toml)" code={CODEX} />
        <Code label="Gemini CLI (writes ~/.gemini/settings.json)" code={GEMINI} />
        <Code label="Cline: MCP Servers, Configure, Configure MCP Servers (cline_mcp_settings.json)" code={CLINE} />
        <Code label="Zed: settings file (or Settings, AI, MCP Servers, Add Local Server)" code={ZED} />
        <p>Any other MCP client that supports stdio servers works with the same command and arguments.</p>
      </Section>
      <Section id="tools" title="Tools">
        <Table head={['Tool', 'Description']} rows={[
          [<code>submit_fix</code>, 'Submits a change to one Deployment’s containers, with an optional claim: the metric it should move, the direction and the minimum effect. Returns a submission ID. Nothing is changed until a person approves.'],
          [<code>get_verdict</code>, 'Returns the verdict, the measured effect and its 95% interval, the guardrail checks, and whether the deployment was changed.'],
          [<code>scorecard</code>, 'Returns each agent’s proven, not proven and made-worse counts.'],
          [<code>history</code>, 'What was already tried on a workload and how it went: each fix’s changes, verdict, who and when. On the Team plan, the whole team’s. submit_fix also reports fixes like this one that were refuted (already_tried) and fixes running now on the workload (running).'],
          [<code>sandbox_up</code>, <><code>sandbox_status</code>, <code>sandbox_submit</code>, <code>sandbox_down</code>: a walled virtual cluster with a copy of one Deployment, where the agent may try anything, then submit what worked.</>],
          [<code>rooms</code>, 'Team plan. The open incident rooms, or one room: its hypotheses, open questions and whole story.'],
          [<code>room_open</code>, 'Team plan. Opens an incident room.'],
          [<code>room_post</code>, 'Team plan. Adds a note, a finding, a hypothesis or its status, a fix it submitted, or hands the room back to a person.'],
          [<code>ask_team</code>, 'Team plan. Asks the people in the room (or the team) a question; the answer arrives in my_work.'],
          [<code>my_work</code>, 'Team plan. Rooms handed to this agent, answers to its questions, and notices.'],
        ]} />
        <p>
          There is no tool to approve a test or apply a fix. The approval commands need a person at a terminal, and the
          Claude Code guard blocks Claude from running them.
        </p>
      </Section>
      <Section id="team" title="Share an agent's record with your team">
        <p>
          On the <a href="/pricing">Team plan</a>, an agent’s fixes still run on the machine the agent runs on, with that
          machine’s cluster access; its records and verdicts are shared with the team and counted on the team scorecard.
          The machine the agent runs on needs Sniffdog Team (<code>sniffdog team install</code>). Create the agent’s key
          with <code>sniffdog referee connect &lt;name&gt;</code> on a CLI that is logged in to the team (agent keys are
          free), and pass your team’s address and the key to the MCP server. If Sniffdog Team is missing, the server
          tells the agent, and its fixes are still tested on that machine:
        </p>
        <Code label="MCP configuration" code={TEAM} />
      </Section>
      <Next links={[
        ['/docs/claude-code', 'Claude Code plugin', 'Adds a guard for live clusters.'],
        ['/docs/cli#referee', 'Referee commands', 'Submit, approve and promote from the CLI.'],
      ]} />
    </DocsLayout>
  );
}

// ── /docs/verification ────────────────────────────────────────────────────────

export function VerificationDoc({ path }: Page) {
  return (
    <DocsLayout path={path} title="How verification works"
      lead="Where a workload can be safely copied, Sniffdog tests a fix as a controlled experiment: one copy of the workload with the fix, one without, on the same traffic at the same time.">
      <Section id="why" title="Why a control copy">
        <p>
          A before-and-after comparison cannot separate the effect of a fix from everything else that changed at the
          same time, such as a traffic drop, a cache warming up or an upstream service recovering. Sniffdog runs two
          copies of the workload behind the same Service, so both receive the same traffic. Anything that affects both
          copies cancels out, and the difference between them is the effect of the fix.
        </p>
        <p>
          Test copies carry the workload’s pod labels, so the Service sends them a share of live traffic alongside the
          original pods. The copy with the fix serves real requests with the unproven change until the test ends or a
          guardrail stops it. The copies also add pods, so they count against quota and cost for the duration of the test.
        </p>
      </Section>
      <Section id="arms" title="Test copies by fix type">
        <Table head={['Fix', 'Copy with the fix', 'Control']} rows={[
          ['Pod template change, such as a memory limit or image', 'New copy with the change', 'New copy without the change, so a fresh restart cannot pass as a fix'],
          ['Restart', 'New copy of the unchanged template', 'The existing pods'],
          ['Capacity change (scaling)', 'Not testable on a copy; never copied', 'Sniffdog’s own fix is measured before and after and labelled as weaker evidence. A fix from another agent is blocked'],
        ]} />
        <p>
          The original Deployment is not changed until a fix is proven and approved. If a fix is not proven, the test
          copies are deleted. Test copies carry the labels <code>sniffdog.io/arm</code> and{' '}
          <code>sniffdog.io/contract</code>. If Sniffdog is interrupted mid-test, the next <code>sniffdog</code> command
          on that machine removes leftover test copies and rolls back an in-flight change, and says so. Until that next
          run, the copies stay. Only Deployments are supported, not StatefulSets or DaemonSets.
        </p>
      </Section>
      <Section id="statistics" title="The statistical test">
        <p>
          Sniffdog measures the difference between the two copies with a sequential test that uses a confidence
          sequence, so the result can be checked continuously as data arrives. The variance is estimated from the data,
          with a correction for the autocorrelation of Prometheus metrics that are averaged over time. In simulation,
          false confirmations stay within the 5% error budget, and a real 22% effect is confirmed in every run. That
          budget has been checked in simulation, not yet on a large set of production incidents, and Sniffdog does not
          claim a formal guarantee.
        </p>
      </Section>
      <Section id="verdicts" title="Verdicts">
        <Table head={['Verdict', 'Meaning']} rows={[
          ['Proven', 'The fix moved the claimed metric by at least the claimed amount, and no guardrail degraded.'],
          ['Not proven', 'The effect was smaller than claimed, or the interval still includes no effect.'],
          ['Made things worse', 'The claimed metric or a guardrail (error rate, p99 latency, restarts) degraded.'],
          ['Couldn’t tell', 'There was not enough data in the time allowed.'],
          ['Blocked', 'The fix could not be tested safely, for example because the metric has no data or the workload is not safe to copy.'],
        ]} />
      </Section>
      <Section id="clone-safety" title="Workloads that are not copied">
        <p>
          A test copy runs the real workload, so a queue consumer or a job runner would process work twice. The
          clone-safety check is a heuristic. Sniffdog refuses to copy a Deployment when no Service routes traffic to it,
          when only headless or metrics and health-only Services select it, when its name, labels or environment look
          like a queue worker, consumer or scheduler, when it mounts a PersistentVolumeClaim, uses host ports or
          hostNetwork, or has no replicas.
        </p>
        <p>
          Annotate a Deployment with <code>sniffdog.io/clone-safe: "false"</code> to forbid copies, or{' '}
          <code>"true"</code> to vouch for a workload you know is safe to copy. Set <code>SNIFFDOG_CLONE=annotated</code>{' '}
          so that nothing is copied without the annotation. A workload with side effects that looks like a web service
          can still be copied, which is why the approval prompt names the workload.
        </p>
        <p>
          When a workload cannot be copied, or has no per-workload metrics, a fix submitted by another agent is blocked.
          For Sniffdog’s own proposed fix, it falls back to a before/after test that changes the Deployment directly after
          your approval. The verdict is labelled before/after, not proven against a control, and states why.
        </p>
      </Section>
      <Section id="metrics" title="Metrics">
        <p>
          Sniffdog reads Prometheus. Without <code>SNIFFDOG_PROMETHEUS_URL</code>, it finds the Prometheus service in the
          cluster and queries it through the API server. The default queries cover kube-prometheus-stack and standard
          HTTP metrics:
        </p>
        <Table head={['Metric', 'Source']} rows={[
          [<code>memory_usage</code>, 'Working set as a percentage of the memory limit (cAdvisor, kube-state-metrics)'],
          [<code>cpu_usage</code>, 'CPU as a percentage of the limit; cpu_throttled_pct measures CFS throttling'],
          [<code>restart_count</code>, 'Container restarts in the last 10 minutes'],
          [<code>readiness_failures</code>, 'Pods that are not ready'],
          [<code>error_rate</code>, 'Share of 5xx responses from http_requests_total'],
          [<code>p99_latency</code>, '99th percentile from http_request_duration_seconds'],
        ]} />
        <p>
          Missing, stale or ambiguous data counts as no data, never as a stable value, so a broken scrape cannot confirm
          a fix. Override or add queries with a JSON file in <code>SNIFFDOG_PROM_QUERIES</code>.
        </p>
      </Section>
      <Section id="gitops" title="Git and Argo CD">
        <p>
          With <code>.sniffdog/gitops.yaml</code>, a proven fix is written to the manifest or Helm values file that owns
          the workload, and opened as a pull request with the receipt. Argo CD self-heal is paused for that application
          before a proven fix is promoted, and restored afterwards. If it cannot be paused, the promotion is blocked,
          because Argo CD would revert the change.
        </p>
      </Section>
      <Next links={[
        ['/docs/install', 'Install Sniffdog', 'Run a verified fix on your cluster.'],
        ['/docs/memory', 'Memory', 'How verdicts inform the next incident.'],
      ]} />
    </DocsLayout>
  );
}

// ── /docs/memory ──────────────────────────────────────────────────────────────

export function MemoryDoc({ path }: Page) {
  return (
    <DocsLayout path={path} title="Memory"
      lead="Sniffdog keeps two kinds of memory: the history of every fix and its verdict, and notes about your systems that persist between sessions.">
      <Section id="fix-memory" title="Fix memory">
        <p>
          Every fix is recorded with its hypothesis, change, prediction, verdict and approver. When a similar incident
          occurs, Sniffdog recalls the fixes that held on similar incidents and proposes them first, ranked by how
          often they worked and how similar the incidents were. A fix that was tried twice on similar incidents and
          never proven is no longer suggested.
        </p>
        <Code label="Terminal" code={'sniffdog fixes                 # every fix and where it is in its lifecycle\nsniffdog fix <id>              # one fix: the change, the proof, the discussion\nsniffdog report <id> -o fix.html   # a tamper-evident receipt for change review'} />
      </Section>
      <Section id="notes" title="Notes">
        <p>
          Notes hold facts you tell the agent once: who owns a service, which namespace is production, what must not be
          restarted during business hours. The agent saves them when you mention them, and starts every session with the
          notes for the cluster it is connected to.
        </p>
        <Code label="Terminal" code={'sniffdog memory                                          # notes for the current cluster\nsniffdog memory add "checkout is owned by the payments team"\nsniffdog memory add "use UTC in every report" --everywhere\nsniffdog memory forget <id>'} />
        <p>In the chat, use <code>/memory</code>, <code>/remember &lt;note&gt;</code> and <code>/forget &lt;id&gt;</code>.</p>
      </Section>
      <Section id="privacy" title="Storage and privacy">
        <ul>
          <li>Notes are scoped to the kubeconfig context they were saved on. Notes added with <code>--everywhere</code> apply to all clusters.</li>
          <li>Secrets such as passwords in connection strings and API tokens are redacted before a note is written.</li>
          <li>Notes and fix history are stored locally in <code>~/.sniffdog</code>, or in your team’s own database when you use a team server. Nothing is sent to Sniffdog. Notes are loaded into each session, so they are sent to your model provider like anything else the agent reads.</li>
        </ul>
      </Section>
    </DocsLayout>
  );
}

// ── /docs/cli ─────────────────────────────────────────────────────────────────

export function CliDoc({ path }: Page) {
  return (
    <DocsLayout path={path} title="CLI reference"
      lead="All sniffdog commands and the environment variables they read. Run sniffdog <command> --help for every option.">
      <Section id="start" title="Getting started">
        <Table head={['Command', 'Description']} rows={[
          [<code>sniffdog</code>, 'Opens the on-call agent. Same as sniffdog chat.'],
          [<code>sniffdog chat [--resume ID]</code>, 'The interactive agent. Investigation is read-only; changes require approval. Sessions can be resumed.'],
          [<code>sniffdog ask "QUESTION" [--json]</code>, 'Answers one question without a prompt. Any change is rejected and reported for later review.'],
          [<code>sniffdog setup</code>, 'Adds a model API key. Run it again to add a fallback. --check tests every key, --budget sets a session limit in USD.'],
          [<code>sniffdog doctor [--plugin]</code>, 'Checks the model, cluster, permissions and metrics, and states what to fix.'],
          [<code>sniffdog memory</code>, 'Lists, adds (add) and removes (forget) the notes the agent keeps.'],
          [<code>sniffdog register</code>, 'Registers this install with your email, or changes it. Registration is optional; the first interactive run offers it.'],
          [<code>sniffdog unregister</code>, 'Deletes your email and this install’s usage records from Sniffdog, and the registration from this machine.'],
        ]} />
      </Section>
      <Section id="chat" title="Commands in the chat">
        <Table head={['Command', 'Description']} rows={[
          [<code>/help</code>, 'Lists the chat commands.'],
          [<code>/doctor</code>, 'Rechecks the connections.'],
          [<code>/fixes</code>, 'Shows the fix tracker.'],
          [<code>/fix &lt;id&gt;</code>, 'Shows one fix.'],
          [<code>/memory</code>, 'Shows the notes for this cluster. /remember and /forget edit them.'],
          [<code>/scorecard</code>, 'Shows each agent’s record.'],
          [<code>/exit</code>, 'Leaves the chat. The session is saved.'],
        ]} />
      </Section>
      <Section id="fixes" title="Fixes">
        <Table head={['Command', 'Description']} rows={[
          [<code>sniffdog fixes</code>, 'Lists fixes. Filter with --status, --by, --since and --service.'],
          [<code>sniffdog fix &lt;id&gt;</code>, 'Shows the hypothesis, change, proof and discussion for one fix.'],
          [<code>sniffdog review &lt;id&gt; --approve</code>, 'Approves a fix and starts its test. Needs a person at a terminal. --reject --reason "..." declines it.'],
          [<code>sniffdog report &lt;id&gt; -o fix.html</code>, 'Writes the receipt as HTML, Markdown or JSON.'],
          [<code>sniffdog verify [file]</code>, 'Checks a receipt, or the integrity of the whole receipt ledger.'],
        ]} />
      </Section>
      <Section id="referee" title="Verifying other agents’ fixes">
        <Table head={['Command', 'Description']} rows={[
          [<code>sniffdog referee connect &lt;name&gt;</code>, 'Registers an agent and prints its setup for Claude Code, MCP clients and scripts.'],
          [<code>sniffdog referee submit fix.json --agent &lt;name&gt;</code>, 'Submits a fix for verification.'],
          [<code>sniffdog referee status &lt;id&gt;</code>, 'Shows the verdict.'],
          [<code>sniffdog referee approve &lt;id&gt;</code>, 'Runs the test on a copy. The original Deployment is not changed. Needs a person at a terminal.'],
          [<code>sniffdog referee promote &lt;id&gt;</code>, 'Applies a proven fix, or opens its pull request. Needs a person at a terminal.'],
          [<code>sniffdog referee reject &lt;id&gt; --reason "..."</code>, 'Declines a fix before or after its test.'],
          [<code>sniffdog referee scorecard</code>, 'Shows each agent’s record.'],
          [<code>sniffdog mcp --agent &lt;name&gt;</code>, 'Runs the MCP server over stdio.'],
        ]} />
        <Code label="fix.json" code={`{
  "workload": { "namespace": "shop", "deployment": "checkout" },
  "change": [{ "container": "app", "resources": { "limits": { "memory": "768Mi" } } }],
  "claim": { "metric": "memory_usage", "direction": "down", "min_effect_pct": 10 }
}`} />
        <p>Only <code>workload</code> and <code>change</code> are required.</p>
      </Section>
      <Section id="team" title="Teams">
        <p>
          These commands work on the <a href="/pricing">Team plan</a>, with the Sniffdog Team add-on:{' '}
          <code>sniffdog team install</code> downloads it from the same signed release as the CLI. Fixes still run on
          your machine, with your own cluster access; the team service stores and shares the records, with change values
          encrypted by your team key.
        </p>
        <Table head={['Command', 'Description']} rows={[
          [<code>sniffdog team install</code>, 'Installs the Sniffdog Team add-on (signed, matching your CLI version).'],
          [<code>sniffdog login sdi_...</code>, 'Joins your team with the invite you were sent. An invite from Sniffdog works once. logout returns to working alone.'],
          [<code>sniffdog team add &lt;name&gt;</code>, 'Invites someone (admins). The invite carries the team key; send it privately.'],
          [<code>sniffdog team key</code>, 'Shows (--show) or sets (--set) the key your team’s change values are encrypted with.'],
          [<code>sniffdog review &lt;id&gt; --approve</code>, 'Approves and runs a fix a teammate proposed, with your own cluster access.'],
          [<code>sniffdog team export -o file</code>, 'A copy of everything the team service holds for your team (admins).'],
          [<code>sniffdog team unlock &lt;id&gt;</code>, 'Frees a fix whose run stopped reporting, after you check the cluster (admins).'],
          [<code>sniffdog team sent</code>, 'Everything this machine sent to the team service, with locked and readable values counted.'],
          [<code>sniffdog team passkey add</code>, 'Adds a passkey (fingerprint, face or screen lock); admins need one to approve staff access.'],
          [<code>sniffdog team access</code>, 'Staff access requests: approve (with your passkey) or deny. log lists every way into your team.'],
          [<code>sniffdog room</code>, 'What is waiting for you (hand-offs, questions, answers, handovers), then the open incident rooms. open, show, note, hyp, handoff @person-or-agent, ask, answer and close work on one room.'],
          [<code>sniffdog team policy</code>, 'The team’s guard rules per namespace (set "prod-*" block). Every member’s guard follows a rule when it is stricter than their own setting.'],
          [<code>sniffdog brief --handover --to @sam</code>, 'Writes the shift handover, adds the team’s open rooms, questions and running fixes, and delivers it to @sam.'],
          [<code>sniffdog share &lt;id&gt; @name</code>, 'Sends a fix and its receipt to a teammate’s inbox.'],
          [<code>sniffdog inbox</code>, 'Shows shared fixes, mentions, assignments and verdicts on watched services.'],
          [<code>sniffdog comment</code>, 'Comments on a fix. @mentions notify teammates.'],
          [<code>sniffdog assign</code>, 'Makes a teammate an owner of a fix.'],
          [<code>sniffdog watch &lt;service&gt;</code>, 'Notifies you about approvals and verdicts for a service.'],
          [<code>sniffdog gitops sync</code>, 'Checks open fix pull requests and restores Argo CD self-heal after merge.'],
        ]} />
      </Section>
      <Section id="environment" title="Environment variables">
        <Table head={['Variable', 'Description']} rows={[
          [<code>ANTHROPIC_API_KEY</code>, 'Used without setup when present. Also OPENAI_API_KEY, GROQ_API_KEY, GOOGLE_API_KEY and OPENROUTER_API_KEY.'],
          [<code>SNIFFDOG_AGENT_MODEL</code>, 'The model as provider:model, for example anthropic:claude-sonnet-5-5 or groq:openai/gpt-oss-120b. Comma-separate a fallback chain.'],
          [<code>SNIFFDOG_KUBE_CONTEXT</code>, 'The kubeconfig context to use instead of the current one.'],
          [<code>SNIFFDOG_KUBE_TIMEOUT</code>, 'Seconds before a Kubernetes call times out. Default 10.'],
          [<code>SNIFFDOG_PROMETHEUS_URL</code>, 'Prometheus outside the cluster. SNIFFDOG_PROMETHEUS_TOKEN adds a bearer token.'],
          [<code>SNIFFDOG_PROM_QUERIES</code>, 'A JSON file that overrides or adds metric queries.'],
          [<code>SNIFFDOG_HOME</code>, 'Where Sniffdog stores its data. Default ~/.sniffdog.'],
          [<code>SNIFFDOG_TELEMETRY</code>, 'Set to off to stop usage statistics and registration (DO_NOT_TRACK=1 works too). See the privacy page.'],
          [<code>SNIFFDOG_EMAIL</code>, 'Registers this install without the first-run prompt, for CI and scripted installs.'],
          [<code>SNIFFDOG_CLONE</code>, 'Set to annotated to copy only Deployments annotated sniffdog.io/clone-safe: "true".'],
          [<code>SNIFFDOG_UNATTENDED_APPROVE</code>, 'Set to 1 to let the approval commands run without a person at a terminal. Off by default; set it deliberately.'],
          [<code>SNIFFDOG_RECEIPT_KEY</code>, 'When set, receipts are also signed with HMAC. Without it, receipts are hash-chained and tamper-evident but not signed.'],
          [<code>SNIFFDOG_SERVER_URL</code>, 'Your team’s address on the Team plan, with SNIFFDOG_TOKEN for a person or SNIFFDOG_AGENT_KEY for an agent.'],
        ]} />
      </Section>
    </DocsLayout>
  );
}
