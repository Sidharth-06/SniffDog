// After `vite build` and the SSR build: write one HTML file per page with its own <head> and structured data,
// then the sitemap. Search engines and link previews get full pages without running JavaScript.
import { mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const { render, routes, site } = await import(pathToFileURL(resolve('dist-ssr/entry-server.js')).href);
const { url: SITE, version, pluginRepo, sourceRepo, faq, pricingFaq } = site();
const template = readFileSync(resolve('dist/index.html'), 'utf8');

const attr = (s) => String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
const ld = (o) => `<script type="application/ld+json">${JSON.stringify({ '@context': 'https://schema.org', ...o })
  .replace(/</g, '\\u003c')}</script>`;

const ORG = { '@type': 'Organization', '@id': `${SITE}/#org`, name: 'Sniffdog', url: `${SITE}/`,
  logo: `${SITE}/favicon.svg`, email: 'hello@sniffdog.dev', sameAs: [sourceRepo, pluginRepo] };
const ORG_REF = { '@type': 'Organization', name: 'Sniffdog', url: `${SITE}/`, logo: `${SITE}/favicon.svg` };
const WEBSITE = { '@type': 'WebSite', '@id': `${SITE}/#website`, name: 'Sniffdog', url: `${SITE}/`,
  publisher: { '@id': `${SITE}/#org` } };
const APP = {
  '@type': 'SoftwareApplication', '@id': `${SITE}/#app`, name: 'Sniffdog', url: `${SITE}/`,
  applicationCategory: 'DeveloperApplication', applicationSubCategory: 'Site reliability engineering',
  operatingSystem: 'macOS, Linux, Windows', softwareVersion: version,
  downloadUrl: `${SITE}/docs/install`, installUrl: `${SITE}/docs/install`,
  description: 'An AI SRE agent for Kubernetes that investigates incidents and tests fixes on a copy of the '
    + 'workload against an unchanged control copy. It also tests fixes from Claude Code, Cursor and other AI agents.',
  featureList: [
    'Read-only incident investigation across pods, events, logs and Prometheus metrics',
    'Fix verification against an unchanged control copy under the same traffic',
    'Claude Code plugin and MCP server for Cursor, VS Code and Windsurf',
    'GitOps pull requests with tamper-evident receipts and Argo CD support',
    'Memory of past fixes and notes about your systems',
  ],
  offers: { '@type': 'Offer', price: '0', priceCurrency: 'USD' },
  publisher: { '@id': `${SITE}/#org` },
};

function structuredData(route) {
  const url = `${SITE}${route.path === '/' ? '/' : route.path}`;
  if (route.kind === 'home') {
    return [ld({ '@graph': [ORG, WEBSITE, APP] }), ld({
      '@type': 'FAQPage',
      mainEntity: faq.map((f) => ({ '@type': 'Question', name: f.q, acceptedAnswer: { '@type': 'Answer', text: f.a } })),
    })];
  }
  if (route.path === '/pricing') {
    return [ld({
      '@type': 'FAQPage', url,
      mainEntity: pricingFaq.map((f) => ({ '@type': 'Question', name: f.q, acceptedAnswer: { '@type': 'Answer', text: f.a } })),
    })];
  }
  if (route.kind !== 'doc' && route.kind !== 'guide') return [];
  const section = route.kind === 'guide' ? { name: 'Guides', item: `${SITE}/guides` } : { name: 'Docs', item: `${SITE}/docs` };
  const crumbs = [{ name: 'Home', item: `${SITE}/` }, section];
  if (route.path !== '/docs' && route.path !== '/guides') crumbs.push({ name: route.crumb, item: url });
  const out = [
    ld({ '@type': 'TechArticle', headline: route.title, description: route.description, url, dateModified: route.updated,
      ...(route.kind === 'guide' && route.path !== '/guides' ? { datePublished: route.updated, author: ORG_REF } : {}),
      inLanguage: 'en', isPartOf: { '@id': `${SITE}/#website` }, publisher: ORG_REF,
      about: { '@id': `${SITE}/#app` } }),
    ld({ '@type': 'BreadcrumbList',
      itemListElement: crumbs.map((c, i) => ({ '@type': 'ListItem', position: i + 1, name: c.name, item: c.item })) }),
  ];
  if (route.path === '/docs/install') {
    out.push(ld({
      '@type': 'HowTo', name: 'Install Sniffdog', description: route.description, totalTime: 'PT5M',
      tool: [{ '@type': 'HowToTool', name: 'kubectl access to a Kubernetes cluster' }],
      step: [
        { name: 'Install the CLI', text: 'On macOS and Linux run curl -fsSL https://sniffdog.dev/install.sh | sh. On Windows run irm https://sniffdog.dev/install.ps1 | iex in PowerShell.' },
        { name: 'Connect a model', text: 'Run sniffdog and paste an API key from Anthropic, OpenAI, Groq, Google or OpenRouter.' },
        { name: 'Check the connection', text: 'Run sniffdog doctor to check the model, the cluster, permissions and metrics.' },
        { name: 'Investigate an incident', text: 'Describe a symptom or paste an alert in the sniffdog chat.' },
      ].map((s, i) => ({ '@type': 'HowToStep', position: i + 1, url: `${url}#${['install', 'first-run', 'connect', 'investigate'][i]}`, ...s })),
    }));
  }
  return out;
}

function page(route) {
  const url = `${SITE}${route.path === '/' ? '/' : route.path}`;
  const t = attr(route.title), d = attr(route.description);
  let html = template
    .replace(/<title>[^<]*<\/title>/, `<title>${t}</title>`)
    .replace(/(<meta name="description" content=")[^"]*"/, `$1${d}"`)
    .replace(/(<link rel="canonical" href=")[^"]*"/, `$1${url}"`)
    .replace(/(<meta property="og:url" content=")[^"]*"/, `$1${url}"`)
    .replace(/(<meta property="og:title" content=")[^"]*"/, `$1${t}"`)
    .replace(/(<meta property="og:description" content=")[^"]*"/, `$1${d}"`)
    .replace(/(<meta name="twitter:title" content=")[^"]*"/, `$1${t}"`)
    .replace(/(<meta name="twitter:description" content=")[^"]*"/, `$1${d}"`)
    .replace(/(<meta property="og:type" content=")[^"]*"/, `$1${route.kind === 'doc' || route.kind === 'guide' ? 'article' : 'website'}"`);
  if (route.kind === 'error') {
    html = html.replace(/(<meta name="robots" content=")[^"]*"/, '$1noindex"').replace(/\s*<link rel="canonical"[^>]*>/, '');
  }
  if (!html.includes('<div id="root"></div>')) throw new Error('index.html has no empty #root to fill');
  html = html.replace('<div id="root"></div>',
    `<div id="root" data-path="${attr(route.path)}">${render(route.path)}</div>`);
  const data = structuredData(route);
  if (data.length) html = html.replace('</head>', `    ${data.join('\n    ')}\n  </head>`);
  return html;
}

const written = [];
for (const route of routes()) {
  const file = route.kind === 'error' ? 'dist/404.html'
    : route.path === '/' ? 'dist/index.html' : `dist${route.path}/index.html`;
  mkdirSync(dirname(resolve(file)), { recursive: true });
  writeFileSync(resolve(file), page(route));
  written.push(`${file} (${route.title})`);
}

const indexed = routes().filter((r) => r.kind !== 'error');
writeFileSync(resolve('dist/sitemap.xml'), `<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
${indexed.map((r) => `  <url>
    <loc>${SITE}${r.path === '/' ? '/' : r.path}</loc>
    <lastmod>${r.updated}</lastmod>
    <changefreq>${r.kind === 'home' ? 'weekly' : 'monthly'}</changefreq>
    <priority>${r.kind === 'home' ? '1.0' : r.path === '/docs/install' ? '0.9' : r.path === '/terms' || r.path === '/privacy' || r.path === '/refunds' ? '0.3' : r.path === '/pricing' || r.path === '/features' || r.kind === 'guide' ? '0.8' : '0.7'}</priority>
  </url>`).join('\n')}
</urlset>
`);
rmSync(resolve('dist-ssr'), { recursive: true, force: true });
console.log(`prerendered ${written.length} pages and sitemap.xml (${indexed.length} URLs)\n  ${written.join('\n  ')}`);
