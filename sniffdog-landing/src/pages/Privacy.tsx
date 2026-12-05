const UPDATED = '5 December 2026';

const COLLECTED: Array<[string, string]> = [
  ['Registration (optional)', 'Your email address and, if you choose to provide them, your name and company. Sniffdog offers registration once, on the first interactive run, and you can skip it. It is never offered when telemetry is turned off or in non-interactive environments such as CI. You can register later with sniffdog register. We send one email to confirm the address is yours and send nothing further until it is confirmed.'],
  ['Usage statistics', 'A random install ID generated on your machine, the Sniffdog version, your operating system and processor architecture, and product events such as a session starting, a fix being submitted or a test completing. Events carry only short values, such as the model provider in use or a test’s outcome.'],
  ['Installation', 'A single event recording the version, operating system and processor architecture. It contains no install ID.'],
  ['Request metadata', 'The country of each request, derived from your IP address by our hosting provider. We do not store IP addresses. They are used briefly to limit registration requests and prevent abuse.'],
];

const NEVER = [
  'Cluster, context, namespace, workload or service names',
  'Logs, events, metrics or Prometheus queries',
  'Your prompts, the agent’s responses or the fixes it proposes',
  'Model API keys, kubeconfig credentials or any other secret',
  'Source code, manifests or Helm values',
];

const USES = [
  'Understanding how Sniffdog is used, and which platforms and versions to support',
  'Finding where people get stuck during setup, and deciding what to build next',
  'Contacting you about Sniffdog, such as changes to the beta or to pricing',
];

const PROVIDERS: Array<[string, string]> = [
  ['Hosting and infrastructure', 'Hosts our website and services and stores the information described on this page.'],
  ['Resend', 'Delivers our email: the message that confirms your registered address, Team plan invitations, and staff access requests to your team.'],
  ['OVHcloud', 'Runs the Team plan service at team.sniffdog.dev, in the EU.'],
  ['Cloudflare R2', 'Stores encrypted-at-rest backups of Team plan data, kept for 30 days.'],
  ['Paddle', 'Sells the Team plan as merchant of record: handles payment, invoices and sales tax under its own terms.'],
];

const TEAM_DATA = [
  'People’s handles and names, and who may see which namespaces',
  'Fix records: the proposed change, its status, verdict, measured effect and evidence (with secrets redacted), the incident it was for, and the cluster’s name',
  'Comments, shares, assignments and inbox items',
  'The team journal: what each person tried, tuned or undid, including namespace and workload names',
  '`sniffdog try` change records, so a teammate can keep or undo a change',
  'Receipts and their hash chain',
];

export function Privacy() {
  return (
    <section className="frame terms">
      <nav className="crumbs" aria-label="Breadcrumb"><a href="/">Home</a> <span aria-hidden="true">/</span> <span>Privacy</span></nav>
      <h1>Privacy Policy</h1>
      <p className="doc-lead">
        The open-source product runs entirely in your environment, and nothing about your infrastructure is sent to
        us. The Team plan shares your team’s fix records through a service we host, as section 6 describes. This policy
        explains what we collect, why, and how you can turn it off or have it deleted.
      </p>
      <p className="doc-meta">Last updated {UPDATED}</p>
      <div className="terms-body">
        <section id="collect">
          <h2>1. Information we collect</h2>
          <div className="table-wrap">
            <table className="ref">
              <tbody>{COLLECTED.map(([k, v]) => <tr key={k}><th scope="row">{k}</th><td>{v}</td></tr>)}</tbody>
            </table>
          </div>
        </section>
        <section id="never">
          <h2>2. Information we never collect</h2>
          <ul>{NEVER.map((n) => <li key={n}>{n}</li>)}</ul>
        </section>
        <section id="model-provider">
          <h2>3. Your model provider</h2>
          <p>
            Sniffdog sends requests directly to the model provider you configure (Anthropic, OpenAI, Groq, Google,
            OpenRouter or your own endpoint). We do not proxy or see this traffic. The provider receives your questions
            and the context the agent gathers to answer them: pod logs (with secrets redacted and output truncated),
            events, metric query results and saved notes. That data is governed by your provider’s terms, which you
            should review before using Sniffdog with a production cluster.
          </p>
        </section>
        <section id="use">
          <h2>4. How we use information</h2>
          <ul>{USES.map((u) => <li key={u}>{u}</li>)}</ul>
          <p>We do not sell your information or use it for advertising.</p>
        </section>
        <section id="service-providers">
          <h2>5. Service providers</h2>
          <p>
            We use a small number of service providers to operate Sniffdog. Each handles data under its own privacy
            policy:
          </p>
          <div className="table-wrap">
            <table className="ref">
              <tbody>{PROVIDERS.map(([k, v]) => <tr key={k}><th scope="row">{k}</th><td>{v}</td></tr>)}</tbody>
            </table>
          </div>
        </section>
        <section id="team">
          <h2>6. The Team plan</h2>
          <p>When your team uses the Team plan, its members’ Sniffdog installations send these to team.sniffdog.dev:</p>
          <ul>{TEAM_DATA.map((t) => <li key={t}>{t}</li>)}</ul>
          <p>
            The values a fix or a change sets, such as environment values and configuration snapshots, are encrypted on
            your machines with a key only your team holds, before they are sent. We store them but cannot read them.
            The service never receives kubeconfigs, cluster credentials, model API keys or Git credentials, and never
            runs anything against your systems: fixes run on your team members’ machines, with their own access.
          </p>
          <h3>Proof, not promises</h3>
          <p>
            Sniffdog Team is closed source, so you should not have to take our word for the above. Instead:
          </p>
          <ul>
            <li>
              <strong>See exactly what leaves your machine.</strong> Every request Sniffdog Team sends, with its full address and
              anything it carries, is also kept, readable, on your machine for 90 days (a request the service never
              answered is not). <code>sniffdog team sent</code> lists it, shows which values were
              locked with your team key and which were readable, and flags readable values that look like a secret.
              That flag is a best-effort check by patterns, not a guarantee. Your security team can compare these files
              with what their own proxy captured.
            </li>
            <li>
              <strong>We read your team’s records only when your admin approves.</strong> Sniffdog staff can read a
              team’s records only through an access request that one of the team’s admins approves with a passkey
              (fingerprint, face or screen lock). Access is read-only, ends after at most two hours, and every read is
              an entry in your team’s access log (<code>sniffdog team access log</code>). Values locked with your team
              key stay locked.
            </li>
            <li>
              <strong>We never hold your logins.</strong> The invite we send a new team is a one-time code: your first
              login turns it into a login only your machine holds. If anyone else used the code first, your login fails
              and your access log shows it. This makes misuse visible; it cannot make it impossible.
            </li>
          </ul>
          <p>
            The limits: whoever runs a server can technically read what is stored on it. We cannot change that, which is
            why the values your fixes change are encrypted with a key we never have, and why the product gives our staff
            no other way into your records than an approved, logged request.
          </p>
          <p>
            Journal entries are kept for 90 days. A team’s data is kept while its plan is active; when a subscription ends
            or a trial is not continued, the team becomes read-only for 30 days, during which an admin can export
            everything with <code>sniffdog team export</code>, and is then deleted. Backups are kept for 30 days more.
            Ask hello@sniffdog.dev to delete a team sooner.
          </p>
        </section>
        <section id="retention">
          <h2>7. Retention</h2>
          <p>
            We keep registration details and usage statistics until you ask us to delete them. On your machine, your
            install ID and registration are stored in <code>~/.sniffdog/install.json</code>.
          </p>
        </section>
        <section id="opt-out">
          <h2>8. Turning off telemetry</h2>
          <p>
            Set <code>SNIFFDOG_TELEMETRY=off</code> or <code>DO_NOT_TRACK=1</code> in your environment. This stops all
            usage statistics, including the installation event, and Sniffdog will not offer registration.
          </p>
        </section>
        <section id="rights">
          <h2>9. Access, correction and deletion</h2>
          <p>
            Run <code>sniffdog unregister</code> to delete your email and this install’s usage records from our
            servers, and your registration from your machine. You can also email{' '}
            <a href="mailto:hello@sniffdog.dev">hello@sniffdog.dev</a> from your registered address, or include the
            install ID from <code>~/.sniffdog/install.json</code>, and we will provide a copy of what we hold, correct
            it or delete it.
          </p>
        </section>
        <section id="website">
          <h2>10. This website</h2>
          <p>sniffdog.dev uses no cookies and no analytics scripts. The pricing page loads Paddle’s checkout only when you choose to subscribe.</p>
        </section>
        <section id="changes">
          <h2>11. Changes to this policy</h2>
          <p>
            We publish changes on this page before they take effect and update the date above. See also our{' '}
            <a href="/terms">terms</a>.
          </p>
        </section>
        <section id="contact">
          <h2>12. Contact</h2>
          <p>
            Questions about this policy or your data: <a href="mailto:hello@sniffdog.dev">hello@sniffdog.dev</a>.
          </p>
        </section>
      </div>
    </section>
  );
}
