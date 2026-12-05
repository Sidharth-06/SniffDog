import { useState, useSyncExternalStore } from 'react';
import { CHECKOUT_FROM, PADDLE, PRICING_FAQ, TEAM_PRICE } from '../content';

const INCLUDED = [
  'The on-call agent: read-only investigation and fix proposals',
  'Fix verification against an unchanged control copy, where the workload can be copied',
  'Claude Code plugin and MCP server for Cursor, VS Code and Windsurf',
  'GitOps pull requests with tamper-evident receipts',
  'Fix memory and notes, stored in your environment',
  'Unlimited clusters, users and fixes',
  'The source code, under Apache-2.0',
];

const TEAM = [
  'Everything in the open-source product',
  'One shared record of fixes, verdicts, receipts, comments and history',
  'A teammate approves and runs a fix with their own cluster access',
  'Each person’s planner learns from the whole team’s verdicts',
  'Change values encrypted with a key only your team holds',
  'Proof, not promises: see every request sent; staff read only with your passkey approval, logged',
  'Incident rooms, hand-offs and questions between people and AI agents',
  'Team guard policy and shared fix history for your agents',
  'Agent scorecard across the team; agent keys free',
  'Email support at hello@sniffdog.dev',
];

const COMMITMENTS = [
  { t: 'At least 30 days’ notice', d: 'Prices are published on this page at least 30 days before any charge applies.' },
  { t: 'No automatic charges', d: 'A trial needs no card, and you are never billed without choosing a plan.' },
  { t: 'Open source stays open', d: 'What has been released under Apache-2.0 remains available under it.' },
];

const opens = new Date(`${CHECKOUT_FROM}T00:00:00Z`).toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' });
const TRIAL = 'mailto:hello@sniffdog.dev?subject=Sniffdog%20Team%20trial&body=Team%20name%3A%20%0AYour%20email%3A%20';
const paddleReady = Boolean(PADDLE.clientToken && PADDLE.monthlyPriceId && PADDLE.yearlyPriceId);
const opensAt = Date.parse(`${CHECKOUT_FROM}T00:00:00Z`);

/** Whether to show the checkout: decided in the browser after the page loads, so the prerendered page (built before
 * the opening day) and the live one agree, and the checkout appears on the opening day without a new deploy. */
const noSubscription = () => () => {};

function useCheckoutOpen(): boolean {
  return useSyncExternalStore(noSubscription, () => paddleReady && Date.now() >= opensAt, () => false);
}

type PaddleJs = { Environment: { set(env: string): void }; Initialize(o: { token: string }): void;
  Checkout: { open(o: { items: Array<{ priceId: string; quantity: number }>; customData?: Record<string, string> }): void } };

/** The trial team this checkout pays for: the link sent with a trial ends in `?team=t_...`, so subscribing keeps the
 * team, its members and everything it recorded, instead of starting a new one. */
function trialTeam(): string | null {
  const team = new URLSearchParams(window.location.search).get('team') ?? '';
  return /^t_[a-z2-7]{10}$/.test(team) ? team : null;
}

let paddleLoading: Promise<PaddleJs> | null = null;
function loadPaddle(): Promise<PaddleJs> {
  paddleLoading ??= new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = 'https://cdn.paddle.com/paddle/v2/paddle.js';
    s.async = true;
    s.onload = () => {
      const p = (window as unknown as { Paddle: PaddleJs }).Paddle;
      if (PADDLE.environment === 'sandbox') p.Environment.set('sandbox');
      p.Initialize({ token: PADDLE.clientToken });
      resolve(p);
    };
    s.onerror = () => { paddleLoading = null; reject(new Error('checkout could not load')); };
    document.head.appendChild(s);
  });
  return paddleLoading;
}

function TeamCard() {
  const [yearly, setYearly] = useState(false);
  const [problem, setProblem] = useState('');
  const checkoutReady = useCheckoutOpen();
  const subscribe = () => {
    setProblem('');
    loadPaddle()
      .then((p) => {
        const team = trialTeam();
        p.Checkout.open({ items: [{ priceId: yearly ? PADDLE.yearlyPriceId : PADDLE.monthlyPriceId, quantity: 1 }],
          ...(team ? { customData: { team_id: team } } : {}) });
      })
      .catch(() => setProblem('The checkout could not load. Try again, or email hello@sniffdog.dev.'));
  };
  return (
    <div className="plan">
      <p className="plan-name">Team</p>
      <p className="plan-price">
        <span>${yearly ? TEAM_PRICE.yearly.toLocaleString('en-US') : TEAM_PRICE.monthly}</span> {yearly ? 'a year' : 'a month'}
      </p>
      <div className="switch" role="group" aria-label="Billing period">
        <button type="button" aria-pressed={!yearly} onClick={() => setYearly(false)}>Monthly</button>
        <button type="button" aria-pressed={yearly} onClick={() => setYearly(true)}>Yearly (2 months free)</button>
      </div>
      <p className="plan-for">
        {TEAM_PRICE.people} people included, then ${TEAM_PRICE.extraPerson} a month per person. For teams that want one
        shared record of incidents and fixes.
      </p>
      {checkoutReady ? (
        <button className="button" type="button" onClick={subscribe}>Subscribe</button>
      ) : (
        <a className="button" href={TRIAL}>Start a free {TEAM_PRICE.trialDays}-day trial</a>
      )}
      {problem && <p className="plan-note" role="alert">{problem}</p>}
      <p className="plan-note">
        {checkoutReady
          ? `Every plan starts with a free ${TEAM_PRICE.trialDays}-day trial on request, without a card.`
          : `No card needed. Subscriptions open on ${opens}; a trial can start today.`}
      </p>
      <ul>
        {TEAM.map((i) => <li key={i}>{i}</li>)}
      </ul>
      <dl>
        {COMMITMENTS.map((c) => <div key={c.t}><dt>{c.t}</dt><dd>{c.d}</dd></div>)}
      </dl>
    </div>
  );
}

export function Pricing() {
  return (
    <>
      <section className="frame hero pricing-hero">
        <h1>Pricing</h1>
        <p className="lead">
          Sniffdog is free and open source. The Team plan adds a hosted service that shares fixes, approvals and
          receipts across your team: ${TEAM_PRICE.monthly} a month for {TEAM_PRICE.people} people.
        </p>
      </section>

      <section className="frame plans" aria-label="Plans">
        <div className="plan plan-current">
          <p className="plan-name">Open source</p>
          <p className="plan-price"><span>$0</span> Apache-2.0</p>
          <p className="plan-for">For anyone running Kubernetes, including in production.</p>
          <a className="button" href="/docs/install">Install Sniffdog</a>
          <ul>
            {INCLUDED.map((i) => <li key={i}>{i}</li>)}
          </ul>
          <p className="plan-note">
            You pay your model provider directly for the tokens you use. Every answer shows its cost, and a session
            budget caps spending.
          </p>
        </div>
        <TeamCard />
      </section>

      <section className="frame block" id="pricing-faq" aria-labelledby="pricing-faq-title">
        <h2 id="pricing-faq-title">Pricing questions</h2>
        <div className="faq">
          {PRICING_FAQ.map((f) => (
            <details key={f.q}>
              <summary>{f.q}</summary>
              <p>{f.a}</p>
            </details>
          ))}
        </div>
        <p className="note">
          See the <a href="/terms">license and terms</a>. Questions about pricing:{' '}
          <a href="mailto:hello@sniffdog.dev">hello@sniffdog.dev</a>.
        </p>
      </section>
    </>
  );
}
