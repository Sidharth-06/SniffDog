import type { ReactNode } from 'react';
import { PLUGIN_REPO, SOURCE_REPO } from '../content';
import { Logo } from './ui';

const NAV: Array<[string, string]> = [
  ['/#how', 'How it works'],
  ['/features', 'Features'],
  ['/docs/claude-code', 'Integrations'],
  ['/pricing', 'Pricing'],
  [SOURCE_REPO, 'GitHub'],
  ['/docs', 'Docs'], // keep last: it is the one link phones show
];

export function Layout({ path, children }: { path: string; children: ReactNode }) {
  const current = (href: string) => (href === '/docs' ? path === '/docs' : path === href);
  return (
    <>
      <a className="skip" href="#content">Skip to content</a>
      <header className="bar">
        <div className="frame bar-in">
          <a href="/" className="brand" aria-label="Sniffdog home"><Logo /> Sniffdog</a>
          <nav aria-label="Main">
            {NAV.map(([href, label]) => (
              <a key={href} href={href} aria-current={current(href) ? 'page' : undefined}>{label}</a>
            ))}
          </nav>
          <a className="button" href="/docs/install">Install</a>
        </div>
      </header>
      <main id="content">{children}</main>
      <footer className="foot">
        <div className="frame foot-in">
          <div className="foot-brand">
            <a href="/" className="brand"><Logo /> Sniffdog</a>
            <p>The AI SRE agent whose fixes prove they work. Free and open source.</p>
          </div>
          <nav aria-label="Product" className="foot-col">
            <h2>Product</h2>
            <a href="/#how">How it works</a>
            <a href="/features">Features</a>
            <a href="/docs/verification">Verification</a>
            <a href="/#security">Security</a>
            <a href="/pricing">Pricing</a>
            <a href="/#faq">FAQ</a>
          </nav>
          <nav aria-label="Documentation" className="foot-col">
            <h2>Documentation</h2>
            <a href="/docs/install">Install</a>
            <a href="/docs/cli">CLI reference</a>
            <a href="/docs/memory">Memory</a>
            <a href="/guides">Guides</a>
            <a href="/docs">All docs</a>
          </nav>
          <nav aria-label="Integrations" className="foot-col">
            <h2>Integrations</h2>
            <a href="/docs/claude-code">Claude Code</a>
            <a href="/docs/mcp">Cursor, VS Code, Codex and more</a>
            <a href={PLUGIN_REPO}>Plugin on GitHub</a>
          </nav>
          <nav aria-label="Company" className="foot-col">
            <h2>Company</h2>
            <a href="/terms">Terms</a>
            <a href="/privacy">Privacy</a>
            <a href="/refunds">Refunds</a>
            <a href={SOURCE_REPO}>Source on GitHub</a>
            <a href="mailto:hello@sniffdog.dev">hello@sniffdog.dev</a>
          </nav>
        </div>
        <div className="frame fine">
          <p>© 2026 Sniffdog. Open source under Apache-2.0. <a href="/terms">Terms</a> · <a href="/privacy">Privacy</a> · <a href="/refunds">Refunds</a> · <a href="/pricing">Pricing</a></p>
        </div>
      </footer>
    </>
  );
}

/** A docs page: the section list beside the article, and where you are above it. */
const DOCS_NAV: Array<{ group: string; pages: Array<[string, string]> }> = [
  { group: 'Get started', pages: [['/docs', 'Overview'], ['/docs/install', 'Install and first run']] },
  { group: 'Integrations', pages: [['/docs/claude-code', 'Claude Code'], ['/docs/mcp', 'Cursor, VS Code, Codex and more']] },
  { group: 'Concepts', pages: [['/docs/verification', 'How verification works'], ['/docs/memory', 'Memory']] },
  { group: 'Reference', pages: [['/docs/cli', 'CLI reference']] },
];

export function DocsLayout({ path, title, lead, children }: { path: string; title: string; lead: string; children: ReactNode }) {
  const here = DOCS_NAV.flatMap((g) => g.pages).find(([href]) => href === path);
  return (
    <div className="frame docs">
      <nav className="docs-nav" aria-label="Documentation">
        {DOCS_NAV.map((g) => (
          <div key={g.group}>
            <h2>{g.group}</h2>
            {g.pages.map(([href, label]) => (
              <a key={href} href={href} aria-current={href === path ? 'page' : undefined}>{label}</a>
            ))}
          </div>
        ))}
      </nav>
      <article className="doc">
        <nav className="crumbs" aria-label="Breadcrumb">
          <a href="/">Home</a> <span aria-hidden="true">/</span> <a href="/docs">Docs</a>
          {path !== '/docs' && here && <> <span aria-hidden="true">/</span> <span>{here[1]}</span></>}
        </nav>
        <h1>{title}</h1>
        <p className="doc-lead">{lead}</p>
        {children}
      </article>
    </div>
  );
}
