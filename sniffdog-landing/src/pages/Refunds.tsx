import { TEAM_PRICE } from '../content';

/** The refund policy for the Team plan (sold by Paddle as merchant of record). */
export function Refunds() {
  return (
    <section className="frame terms">
      <nav className="crumbs" aria-label="Breadcrumb"><a href="/">Home</a> <span aria-hidden="true">/</span> <span>Refunds</span></nav>
      <h1>Refund policy</h1>
      <p className="doc-lead">
        Sniffdog itself is free and open source. This policy covers the paid Team plan.
      </p>
      <div className="terms-body">
        <section>
          <h2>Try before you pay</h2>
          <p>
            Every Team plan starts with a free {TEAM_PRICE.trialDays}-day trial without a card. A trial never turns
            into a paid plan unless you choose one.
          </p>
        </section>
        <section>
          <h2>14 days, no questions</h2>
          <p>
            If the Team plan is not right for you, ask within 14 days of your first payment and we refund it in full,
            monthly or yearly. The same applies within 14 days of a yearly renewal.
          </p>
        </section>
        <section>
          <h2>After that</h2>
          <p>
            You can cancel at any time. Your team keeps working until the end of the period you paid for, then becomes
            read-only for 30 days so an admin can export everything, as the <a href="/terms#team-plan">terms</a>{' '}
            describe. Monthly payments after the first, and the rest of a yearly period after its first 14 days, are not
            refunded in part.
          </p>
          <p>
            Charges for extra people (${TEAM_PRICE.extraPerson} a month each beyond {TEAM_PRICE.people}) follow the
            people on your team; if you were charged for someone you had already removed, or charged in error, we refund
            it.
          </p>
        </section>
        <section>
          <h2>How to ask</h2>
          <p>
            Email <a href="mailto:hello@sniffdog.dev">hello@sniffdog.dev</a> from the address you subscribed with, or
            use the link in your receipt. Our payments are handled by Paddle, our merchant of record, which returns the
            money to the original payment method, usually within 5 to 10 business days.
          </p>
          <p>
            This policy does not limit any right you have under the consumer law of your country.
          </p>
        </section>
      </div>
    </section>
  );
}
