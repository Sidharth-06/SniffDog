import type { ReactNode } from 'react';
import { Code } from '../components/ui';
import { FEATURES, type Feature } from '../content';

function Section({ f, children }: { f: Feature; children?: ReactNode }) {
  return (
    <section className="frame feature" id={f.id} aria-labelledby={`${f.id}-h`}>
      <div className="text">
        <h2 id={`${f.id}-h`}>{f.title}</h2>
        <p>{f.lead}</p>
        {f.link && <p><a className="link" href={f.link[0]}>{f.link[1]}</a></p>}
      </div>
      <div>
        <ul className="ticks">{f.points.map((p) => <li key={p}>{p}</li>)}</ul>
        {f.code && <Code label={f.code[0]} code={f.code[1]} />}
        {children}
      </div>
    </section>
  );
}

export function Features() {
  return (
    <>
      <section className="frame hero features-hero">
        <h1>Features</h1>
        <p className="lead">
          Everything Sniffdog does, from the first question about an incident to a verified fix in Git. Every feature here is
          free and open source.
        </p>
        <nav className="toc" aria-label="On this page">
          {FEATURES.map((f) => <a key={f.id} href={`#${f.id}`}>{f.title}</a>)}
        </nav>
      </section>
      {FEATURES.map((f) => <Section key={f.id} f={f} />)}
      <section className="frame block cta" aria-labelledby="features-cta">
        <h2 id="features-cta">Try it on your cluster</h2>
        <p>Install Sniffdog in one line and run your first verified fix.</p>
        <div className="actions">
          <a className="button" href="/docs/install">Install Sniffdog</a>
          <a className="link" href="/pricing">See pricing</a>
        </div>
      </section>
    </>
  );
}
