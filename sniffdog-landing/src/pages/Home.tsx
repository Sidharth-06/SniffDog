import { useState } from 'react';
import { Trace } from '../components/Trace';
import { TwoReadings } from '../components/TwoReadings';
import { DiffBlock } from '../components/Visuals';
import { Code } from '../components/ui';
import { FAQ, FEATURES, INSTALL_UNIX, INSTALL_WINDOWS, PLUGIN_INSTALL, SOURCE_REPO } from '../content';

const STEPS = [
  {
    t: 'Investigate',
    d: 'Sniffdog starts from an alert you paste or a question in your terminal, and reads pods, events, logs and Prometheus metrics with read-only tools.',
  },
  {
    t: 'Propose a testable fix',
    d: 'Each fix states the change, the metric it should move, by how much and within what time, and the conditions that stop the test.',
  },
  {
    t: 'Test against a control',
    d: 'The fix runs on a copy of the workload alongside an identical, unchanged copy. Both carry the workload’s pod labels, so each serves a share of live traffic until the test completes or a guardrail stops it. The original Deployment is untouched, and the copies add pods only for the duration of the test. Workloads that cannot be safely copied are blocked or receive a clearly labelled before/after test.',
  },
  {
    t: 'Ship what is proven',
    d: 'An approved fix is applied, or opened as a pull request with a tamper-evident receipt. A fix that fails is discarded with its test copies.',
  },
];

const SECURITY = [
  { t: 'Human approval', d: 'Starting a test and changing production each require a person to approve. The MCP tools have no approve operation, the approval commands need a person at a terminal, and the Claude Code plugin blocks Claude from running them.' },
  { t: 'Read-only investigation', d: 'Investigation tools only list and read pods, Deployments, events, logs and metrics, never Secrets or environment values. Access itself is governed by the kubeconfig you provide; running a test also requires permission to create and delete Deployments.' },
  { t: 'Scoped changes', d: 'Protected namespaces, limits on change size, and no scale-downs. A fix can only modify the workload linked to the incident.' },
  { t: 'Prompt-injection mitigation', d: 'Log lines are treated as data. A best-effort filter removes instruction-like lines and secrets are redacted by pattern before a model reads them. This reduces the risk of prompt injection; it does not eliminate it.' },
  { t: 'Automatic rollback', d: 'Abort conditions stop a test as soon as a guardrail metric degrades. If Sniffdog is interrupted mid-test, the next sniffdog command on that machine removes leftover test copies, rolls back an in-flight change and says so. Until then, the copies stay.' },
  { t: 'Runs in your environment', d: 'Fix history, receipts and notes stay in your environment, on your machine or in your team’s own database. Nothing about your cluster is sent to Sniffdog. Only the model provider you configure receives your questions and the context the agent reads to answer them: pod logs (with secrets redacted and output truncated), events, metric results and saved notes.' },
  { t: 'Cost controls', d: 'Every answer reports its token usage and cost, and a per-session budget caps spending on model calls.' },
  { t: 'Open source', d: 'The code is open source under Apache-2.0, so you can audit and change it before you give Sniffdog access to a cluster.', href: SOURCE_REPO, link: 'Read the source on GitHub' },
];

const SCORECARD = [
  { agent: 'agent:claude', proven: 7, notProven: 1, worse: 0, score: '0.53', effect: '+31%' },
  { agent: 'agent:bits', proven: 11, notProven: 2, worse: 1, score: '0.52', effect: '+23%' },
  { agent: 'agent:seer', proven: 4, notProven: 4, worse: 1, score: '0.19', effect: '+8%' },
];

const INSTALLERS = {
  unix: { name: 'macOS and Linux', label: 'Terminal', code: INSTALL_UNIX },
  windows: { name: 'Windows', label: 'PowerShell', code: INSTALL_WINDOWS },
} as const;

const INTEGRATIONS = [
  { t: 'Claude Code', d: 'A plugin that sends Claude’s fixes for verification and flags kubectl and Helm write commands run from Claude’s shell. A safety net, not a security boundary.', href: '/docs/claude-code', link: 'Set up the plugin' },
  { t: 'Cursor, VS Code, Windsurf', d: 'An MCP server with three tools: submit a fix, read its verdict, and view the per-agent scorecard.', href: '/docs/mcp', link: 'Add the MCP server' },
  { t: 'Custom agents', d: 'Submit a fix as JSON from a script or your own incident bot, from the CLI or over HTTP, with HMAC-signed callbacks.', href: '/docs/cli#referee', link: 'Read the reference' },
];

function GetStarted() {
  const [os, setOs] = useState<keyof typeof INSTALLERS>('unix');
  const pick = INSTALLERS[os];
  return (
    <section className="frame block split" id="install" aria-labelledby="install-title">
      <div className="text">
        <h2 id="install-title">Get started in minutes</h2>
        <p>
          Install Sniffdog with one command, then run <code>sniffdog</code>. The first run asks for an API key
          from Anthropic, OpenAI, Groq, Google or OpenRouter, and offers optional email registration. Sniffdog uses
          your current kubeconfig context and finds your Prometheus automatically.
        </p>
        <p>Nothing to deploy in your cluster. Free and open source: <a className="link" href="/pricing">see pricing</a>.</p>
        <p><a className="link" href="/docs/install">Read the installation guide</a></p>
      </div>
      <div>
        <div className="switch" role="group" aria-label="Operating system">
          {(Object.keys(INSTALLERS) as Array<keyof typeof INSTALLERS>).map((k) => (
            <button key={k} type="button" aria-pressed={os === k} onClick={() => setOs(k)}>{INSTALLERS[k].name}</button>
          ))}
        </div>
        <Code label={pick.label} code={pick.code} />
        <Code label="Then" code="sniffdog" />
      </div>
    </section>
  );
}

export function Home() {
  return (
    <>
      <section className="hero frame">
        <h1>The AI SRE agent whose fixes prove they work</h1>
        <p className="lead">
          Sniffdog investigates Kubernetes incidents, proposes a fix and, where the workload can be safely copied,
          tests it on a copy against an unchanged control. You see the measured effect before the original
          Deployment is changed. It also tests fixes from Claude Code, Cursor and other AI agents.
        </p>
        <div className="actions">
          <a className="button" href="/docs/install">Install Sniffdog</a>
          <a className="link" href="#how">How it works</a>
          <a className="link" href={SOURCE_REPO}>View on GitHub</a>
        </div>
        <Trace />
        <p className="note">Illustrative example, not a real measurement.</p>
      </section>

      <section className="frame block" id="why" aria-labelledby="why-title">
        <div className="text">
          <h2 id="why-title">Why before-and-after checks mislead</h2>
          <p>
            Incidents often resolve for reasons unrelated to the fix: traffic drops, caches warm up, an upstream
            dependency recovers. A before-and-after comparison credits the fix with all of it. Sniffdog compares the
            fixed copy with an unchanged copy under the same traffic, so it measures the effect of the fix alone.
          </p>
          <p>
            <a className="link" href="/docs/verification">How verification works</a> ·{' '}
            <a className="link" href="/guides/verify-kubernetes-fix">How to verify a Kubernetes fix</a>
          </p>
        </div>
        <TwoReadings />
      </section>

      <section className="frame block" id="how" aria-labelledby="how-title">
        <h2 id="how-title">How Sniffdog fixes an incident</h2>
        <ol className="steps">
          {STEPS.map((s) => (
            <li key={s.t}><h3>{s.t}</h3><p>{s.d}</p></li>
          ))}
        </ol>
      </section>

      <section className="frame block" id="features" aria-labelledby="features-title">
        <h2 id="features-title">Everything in Sniffdog</h2>
        <ul className="cards features-grid">
          {FEATURES.filter((f) => f.id !== 'verification').map((f) => ( // verification has its own sections above
            <li key={f.id}>
              <h3><a href={`/features#${f.id}`}>{f.title}</a></h3>
              <p>{f.lead}</p>
            </li>
          ))}
        </ul>
      </section>

      <section className="frame block split" id="agents" aria-labelledby="agents-title">
        <div className="text">
          <h2 id="agents-title">Verify fixes from any AI agent</h2>
          <p>
            AI agents increasingly make changes to production systems. In a 2026 benchmark of language models on
            microservice incident recovery, 39.5% to 62% of correctly diagnosed incidents still received an invalid
            recovery action.<sup><a href="#source-1" aria-label="Source">1</a></sup>
          </p>
          <p>
            Sniffdog tests each change an agent proposes against an unchanged copy, or blocks it when the workload cannot
            be copied, and returns a verdict: proven, not proven, or made things worse, with the measured effect and its 95% interval. A scorecard tracks
            each agent’s record over time.
          </p>
        </div>
        <figure className="ledger">
          <table>
            <caption>Fixes by agent, tested against a control</caption>
            <thead>
              <tr><th scope="col">Agent</th><th scope="col">Proven</th><th scope="col">Not proven</th><th scope="col">Worse</th><th scope="col">Score</th><th scope="col">Effect</th></tr>
            </thead>
            <tbody>
              {SCORECARD.map((r) => (
                <tr key={r.agent}>
                  <th scope="row">{r.agent}</th><td>{r.proven}</td><td>{r.notProven}</td>
                  <td className={r.worse ? 'harm' : ''}>{r.worse}</td><td>{r.score}</td><td>{r.effect}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <figcaption>Example data. Score is the lower bound of a 95% Wilson interval on the proven rate.</figcaption>
        </figure>
      </section>

      <section className="frame block" id="integrations" aria-labelledby="integrations-title">
        <h2 id="integrations-title">Works with the tools you already use</h2>
        <ul className="cards">
          {INTEGRATIONS.map((i) => (
            <li key={i.t}>
              <h3>{i.t}</h3>
              <p>{i.d}</p>
              <a className="link" href={i.href}>{i.link}</a>
            </li>
          ))}
        </ul>
        <div className="integration-code">
          <Code label="Claude Code" code={PLUGIN_INSTALL} />
        </div>
      </section>

      <section className="frame block split" id="git" aria-labelledby="git-title">
        <div className="text">
          <h2 id="git-title">GitOps-native delivery</h2>
          <p>
            Each fix is prepared on its own branch, and nothing is pushed until the fix is proven. The pull request
            contains the change and a tamper-evident receipt that records the prediction, the measurement and the
            approver.
          </p>
          <p>
            Argo CD self-heal is paused for the affected application before a proven fix is promoted, and restored
            afterwards. Comments and formatting in your manifests and Helm values are preserved.
          </p>
        </div>
        <DiffBlock />
      </section>

      <section className="frame block" id="security" aria-labelledby="security-title">
        <h2 id="security-title">Security and control</h2>
        <dl className="safety">
          {SECURITY.map((s) => (
            <div key={s.t}>
              <dt>{s.t}</dt>
              <dd>{s.d}{s.href && <> <a className="link" href={s.href}>{s.link}</a></>}</dd>
            </div>
          ))}
        </dl>
      </section>

      <GetStarted />

      <section className="frame block" id="faq" aria-labelledby="faq-title">
        <h2 id="faq-title">Frequently asked questions</h2>
        <div className="faq">
          {FAQ.map((f) => (
            <details key={f.q}>
              <summary>{f.q}</summary>
              <p>{f.a}</p>
            </details>
          ))}
        </div>
      </section>

      <section className="frame block cta" aria-labelledby="cta-title">
        <h2 id="cta-title">Stop guessing whether the fix worked</h2>
        <p>Sniffdog is free and open source. Install it and run your first verified fix today.</p>
        <div className="actions">
          <a className="button" href="/docs/install">Install Sniffdog</a>
          <a className="link" href="/docs">Read the docs</a>
        </div>
      </section>

      <aside className="frame sources" aria-label="Sources">
        <p id="source-1">
          1. R2Act (Qi et al., 2026), as cited in Incident-Arena, arXiv 2610.00648. Scorecard figures on this page are
          example data.
        </p>
      </aside>
    </>
  );
}
