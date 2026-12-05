import license from '../legal/LICENSE.txt?raw';
import { SOURCE_REPO, TEAM_PRICE } from '../content';

/** What applies to the software (the license file, exactly as the repository has it) and to our services. */
export function Terms() {
  return (
    <section className="frame terms">
      <nav className="crumbs" aria-label="Breadcrumb"><a href="/">Home</a> <span aria-hidden="true">/</span> <span>Terms</span></nav>
      <h1>License and terms</h1>
      <p className="doc-lead">
        Sniffdog is open source under the Apache License 2.0. The code is at <a href={SOURCE_REPO}>GitHub</a>.
      </p>
      <div className="terms-body">
        <section>
          <h2>Earlier releases</h2>
          <p>Releases up to 0.2.2 were published under the earlier Sniffdog beta license.</p>
        </section>
        <section>
          <h2>Name and logo</h2>
          <p>
            The license does not grant rights to the Sniffdog name or logo. A modified version must be distributed
            under a different name.
          </p>
        </section>
        <section>
          <h2>Your data</h2>
          <p>
            Sniffdog runs where you install it. What it sends to us, and how to turn that off, is described in the{' '}
            <a href="/privacy">privacy policy</a>. If you configure a model provider, your questions and what Sniffdog
            reads to answer them go to that provider under its terms.
          </p>
        </section>
        <section id="team-plan">
          <h2>Team plan</h2>
          <p>
            The Team plan is a hosted service, sold by Paddle as merchant of record. It costs ${TEAM_PRICE.monthly} a month
            or ${TEAM_PRICE.yearly.toLocaleString('en-US')} a year for {TEAM_PRICE.people} people, plus $
            {TEAM_PRICE.extraPerson} a month for each extra person; price changes are published on the{' '}
            <a href="/pricing">pricing page</a> at least 30 days before they apply. A trial lasts {TEAM_PRICE.trialDays}{' '}
            days, needs no card, and is never turned into a paid plan without you choosing one. Refunds follow the{' '}
            <a href="/refunds">refund policy</a>.
          </p>
          <p>
            When a subscription ends or a payment fails, the team becomes read-only for 30 days: everyone can still
            read, and an admin can export its data with <code>sniffdog team export</code>. Then the team’s data is
            deleted. The service is provided without an uptime guarantee; when it cannot be reached, Sniffdog keeps
            working on each machine and sends its records later.
          </p>
          <p>
            The Team plan uses Sniffdog Team, a closed-source add-on to the open-source CLI. You may install and use it
            while your team has an active subscription or trial, to use the Team plan service. You may not copy (except
            to install it), modify, decompile or redistribute it, or use it to build a service that replaces ours,
            except where the law allows it despite this. Its license ships with it.
          </p>
        </section>
        <section id="license">
          <h2>Apache License 2.0</h2>
          <p>The software is provided without warranty, as sections 7 and 8 set out.</p>
          <pre className="license-text">{license}</pre>
        </section>
      </div>
    </section>
  );
}
