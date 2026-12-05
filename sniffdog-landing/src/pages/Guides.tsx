import type { ReactNode } from 'react';
import { Code } from '../components/ui';
import { GUIDES, PLUGIN_INSTALL } from '../content';

function Article({ path, title, lead, children }: { path: string; title: string; lead: string; children: ReactNode }) {
  const others = GUIDES.filter((g) => g.path !== path);
  return (
    <article className="frame terms guide">
      <nav className="crumbs" aria-label="Breadcrumb">
        <a href="/">Home</a> <span aria-hidden="true">/</span> <a href="/guides">Guides</a> <span aria-hidden="true">/</span>{' '}
        <span>{title}</span>
      </nav>
      <h1>{title}</h1>
      <p className="doc-lead">{lead}</p>
      <p className="byline">Sniffdog · Updated November 2026</p>
      <div className="terms-body">{children}</div>
      <nav className="next" aria-label="More guides">
        {others.map((g) => <a key={g.path} href={g.path}><strong>{g.title}</strong><span>{g.summary}</span></a>)}
      </nav>
    </article>
  );
}

const H = ({ id, children }: { id: string; children: ReactNode }) => <h2 id={id}>{children}</h2>;

export function GuidesHome() {
  return (
    <section className="frame terms">
      <nav className="crumbs" aria-label="Breadcrumb"><a href="/">Home</a> <span aria-hidden="true">/</span> <span>Guides</span></nav>
      <h1>Guides</h1>
      <p className="doc-lead">Practical guides on AI agents for site reliability, verifying fixes, and running AI tools safely on Kubernetes.</p>
      <nav className="next" aria-label="Guides">
        {GUIDES.map((g) => <a key={g.path} href={g.path}><strong>{g.title}</strong><span>{g.summary}</span></a>)}
      </nav>
    </section>
  );
}

export function WhatIsAiSre({ path }: { path: string }) {
  return (
    <Article path={path} title="What is an AI SRE agent?"
      lead="An AI SRE agent is software that uses a language model to investigate production incidents and propose or apply fixes, the way a site reliability engineer would. Here is what they do, where they go wrong, and what to require before you trust one.">
      <section>
        <H id="definition">A short definition</H>
        <p>
          An AI SRE agent connects a large language model to your operational data and tools. When something breaks, it
          reads alerts, logs, events, metrics and configuration, forms a hypothesis about the cause, and suggests a
          remediation, such as raising a memory limit, rolling back an image or changing a setting. Some agents only
          advise; others can make changes, usually with human approval.
        </p>
      </section>
      <section>
        <H id="what-they-do">What AI SRE agents do</H>
        <ul>
          <li><strong>Investigation.</strong> Gather evidence across many sources faster than a person can, and summarise it.</li>
          <li><strong>Diagnosis.</strong> Connect symptoms to likely causes, for example restarts with exit code 137 to an out-of-memory kill.</li>
          <li><strong>Remediation.</strong> Propose or apply a change to fix the problem.</li>
          <li><strong>Memory.</strong> Recall how similar incidents were resolved before.</li>
        </ul>
        <p>
          Compared with runbook automation, an agent can handle situations nobody wrote a runbook for. Compared with
          AIOps tools that detect anomalies, it goes further, from detection to a proposed action.
        </p>
      </section>
      <section>
        <H id="risks">Where they go wrong</H>
        <p>
          Diagnosis is not the hard part. In a 2026 benchmark of language models on microservice incident recovery, between 39.5% and 62% of correctly
          diagnosed incidents still received an invalid recovery action (R2Act, Qi et al., 2026, as cited in
          Incident-Arena, arXiv 2610.00648). An
          agent can identify the cause correctly and still apply a fix that does nothing, or makes things worse.
        </p>
        <p>
          The usual way to check a fix compounds the problem. Comparing metrics before and after a change credits the fix
          with everything else that happened at the same time: a drop in traffic, a cache warming up, an upstream service
          recovering. An agent judged this way can look effective while its fixes have no effect.
        </p>
        <p>
          Agents also read untrusted input. Log lines and alert text can contain instructions, and an agent that follows
          them can be steered into harmful actions.
        </p>
      </section>
      <section>
        <H id="checklist">What to require before production use</H>
        <ul>
          <li><strong>Read-only investigation by default</strong>, with changes possible only through a separate, controlled path.</li>
          <li><strong>Human approval</strong> for every change to production.</li>
          <li><strong>Verification of each fix</strong> against a control, not a before-and-after comparison.</li>
          <li><strong>Automatic rollback</strong> when a fix fails or a guardrail metric degrades.</li>
          <li><strong>An audit trail</strong>: what was changed, what it was expected to do, what it did, and who approved it.</li>
          <li><strong>Prompt-injection mitigation</strong>: logs treated as data, with instruction-like text filtered and secrets redacted. Filters reduce the risk; they do not remove it.</li>
          <li><strong>Data residency</strong>: where incident data and history are stored, and who can read them.</li>
          <li><strong>Cost visibility</strong>: model usage per answer, and a budget that stops runaway loops.</li>
        </ul>
      </section>
      <section>
        <H id="sniffdog">How Sniffdog approaches it</H>
        <p>
          Sniffdog is an AI SRE agent for Kubernetes built around the verification step. It investigates read-only,
          proposes each fix with a prediction it can fail, and, where the workload can be safely copied, tests the fix
          on a copy next to an unchanged copy under the same traffic before the original Deployment is changed. It can
          also test fixes proposed by other agents, such as Claude Code or Cursor. See <a href="/features">all features</a> or{' '}
          <a href="/docs/install">install it</a>; it is free and open source.
        </p>
      </section>
    </Article>
  );
}

export function VerifyFix({ path }: { path: string }) {
  return (
    <Article path={path} title="How to verify that a Kubernetes fix worked"
      lead="After you change a Deployment to fix an incident, how do you know the change is what helped? This guide explains why the common check is unreliable and how to measure a fix properly.">
      <section>
        <H id="before-after">The problem with before and after</H>
        <p>
          The usual check is to compare a metric before and after the change: memory dropped, errors fell, so the fix
          worked. But incidents often resolve on their own. Traffic drops after a peak, caches warm up, a slow dependency
          recovers. A before-and-after comparison attributes all of that to your change. You can roll out a fix that does
          nothing and see a convincing improvement.
        </p>
      </section>
      <section>
        <H id="control">Compare against a control</H>
        <p>
          Run the fixed version next to an unchanged version, at the same time, under the same traffic. Anything that
          affects both, such as traffic or a recovering dependency, cancels out. The difference between the two is the
          effect of the fix.
        </p>
        <ol>
          <li>Create two copies of the Deployment: one with the fix, one without. Fresh copies on both sides matter: a newly restarted pod often looks healthier than an old one, regardless of the fix.</li>
          <li>Keep the pod labels the Service selects on, so both copies receive a share of the same traffic. Add a label such as <code>arm: fix</code> and <code>arm: control</code> to tell them apart.</li>
          <li>Measure the same metric for each copy over the same window.</li>
          <li>Compare the two, and decide in advance what difference counts as a real effect.</li>
        </ol>
        <p>A first look at memory use per copy in Prometheus, using cAdvisor metrics:</p>
        <Code label="PromQL" code={'sum by (pod) (container_memory_working_set_bytes{namespace="shop", pod=~"checkout-(fix|control)-.*", container!=""})'} />
        <p>
          Check the change itself with a server-side dry run before creating anything, so the API server validates it
          against admission controls:
        </p>
        <Code label="Terminal" code="kubectl apply -f checkout-fix.yaml --dry-run=server" />
      </section>
      <section>
        <H id="statistics">Decide with statistics, not a glance</H>
        <p>
          Metrics are noisy, and Prometheus rates are averaged over time, so consecutive samples are correlated. Checking
          a chart repeatedly until it looks good inflates false positives. Use a test that stays valid when you look at
          the data more than once, such as a sequential test with a confidence sequence, and set the minimum effect
          you care about before you start.
        </p>
      </section>
      <section>
        <H id="guardrails">Set guardrails and an exit</H>
        <ul>
          <li>Watch error rate, p99 latency and restarts on the fixed copy, and stop the test if they degrade.</li>
          <li>Do not copy workloads that would do real work twice, such as queue consumers or anything with a PersistentVolumeClaim.</li>
          <li>Pause GitOps self-heal (for example Argo CD) for the application during the test, or it will revert your copies.</li>
          <li>Remove both copies when the test ends, whatever the result.</li>
        </ul>
      </section>
      <section>
        <H id="automate">Automate it</H>
        <p>
          Sniffdog runs this whole procedure for each fix: it creates both copies behind the same Service, measures them
          with a sequential test, stops on guardrails, cleans up, and returns a verdict with the measured effect and
          its 95% interval. The original Deployment is not changed until the fix is proven and approved, but the test
          copies receive a share of live traffic while the test runs, so the copy with the fix serves real requests.
          Workloads it cannot safely copy, such as ones with no Service routing to them, are not tested this way. Read{' '}
          <a href="/docs/verification">how verification works</a> or <a href="/docs/install">install Sniffdog</a>.
        </p>
      </section>
    </Article>
  );
}

export function ClaudeCodeK8s({ path }: { path: string }) {
  return (
    <Article path={path} title="Using Claude Code with Kubernetes safely"
      lead="Claude Code can investigate and fix Kubernetes problems from your terminal. Giving an AI agent access to a live cluster needs a few safeguards. This guide covers them."
    >
      <section>
        <H id="risk">The risk</H>
        <p>
          With a working kubeconfig, an agent can run any kubectl or Helm command your account can. A plausible but wrong
          fix, such as scaling down the wrong Deployment or patching a resource limit in production, takes effect
          immediately. Logs and events the agent reads can also contain text that tries to instruct it.
        </p>
      </section>
      <section>
        <H id="read-only">1. Start with read-only access</H>
        <p>
          Give the agent a kubeconfig context bound to a read-only role. Kubernetes ships a <code>view</code>{' '}
          ClusterRole that can read most resources but not Secrets:
        </p>
        <Code label="Terminal" code={'kubectl create serviceaccount ai-reader -n ops\nkubectl create clusterrolebinding ai-reader-view --clusterrole=view --serviceaccount=ops:ai-reader'} />
        <p>Investigation needs no more than this. Changes should go through a separate path that a person approves.</p>
      </section>
      <section>
        <H id="guard">2. Guard commands that change the cluster</H>
        <p>
          Claude Code supports hooks, which run before a tool call and can allow, block or ask about it. A PreToolUse hook
          on shell commands can let read-only kubectl commands through and stop anything that changes a live cluster,
          such as <code>kubectl apply</code>, <code>patch</code>, <code>scale</code>, <code>delete</code> or{' '}
          <code>helm upgrade</code>, unless it is a dry run.
        </p>
      </section>
      <section>
        <H id="dry-run">3. Dry-run every change</H>
        <p>A server-side dry run validates a change against the API server and admission webhooks without persisting it:</p>
        <Code label="Terminal" code="kubectl apply -f fix.yaml --dry-run=server" />
      </section>
      <section>
        <H id="verify">4. Verify the fix before production</H>
        <p>
          A change that passes validation can still fail to fix the problem. Test it on a copy of the workload against an
          unchanged control copy, as described in{' '}
          <a href="/guides/verify-kubernetes-fix">how to verify that a Kubernetes fix worked</a>, and only then apply it.
        </p>
      </section>
      <section>
        <H id="plugin">Do all of this with one plugin</H>
        <p>
          The Sniffdog plugin for Claude Code adds a guard hook that catches kubectl and Helm write commands Claude runs
          from its shell, and sends Claude’s fixes to Sniffdog to be tested against a control. The guard is a safety
          net, not a security boundary: it cannot see changes made through scripts, other tools or API calls, so keep
          the read-only kubeconfig from step 1 as the real limit. Claude can submit fixes and read verdicts. There is
          no approve operation in its tools, and the plugin blocks Claude from running the approval commands, so
          approving a test or a production change stays with you.
        </p>
        <Code label="Claude Code" code={PLUGIN_INSTALL} />
        <p>
          See the <a href="/docs/claude-code">Claude Code plugin documentation</a>. The plugin needs the Sniffdog CLI,
          which installs in one line and is free and open source.
        </p>
      </section>
    </Article>
  );
}
