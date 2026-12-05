import type { ReactElement } from 'react';
import { Features } from './pages/Features';
import { ClaudeCodeK8s, GuidesHome, VerifyFix, WhatIsAiSre } from './pages/Guides';
import { Home } from './pages/Home';
import { ClaudeCodeDoc, CliDoc, DocsHome, InstallDoc, McpDoc, MemoryDoc, VerificationDoc } from './pages/Docs';
import { NotFound } from './pages/NotFound';
import { Pricing } from './pages/Pricing';
import { Privacy } from './pages/Privacy';
import { Terms } from './pages/Terms';
import { Refunds } from './pages/Refunds';

export type Route = {
  path: string;
  title: string; // the <title>: what a search result shows
  description: string; // the meta description: the snippet under it
  kind: 'home' | 'doc' | 'guide' | 'page' | 'error';
  crumb?: string;
  updated: string; // when this page's content last changed (YYYY-MM-DD): sitemap lastmod and dateModified
  render: (path: string) => ReactElement;
};

export const ROUTES: Route[] = [
  {
    updated: '2026-12-05',
    path: '/', kind: 'home',
    title: 'Sniffdog: AI SRE agent that tests Kubernetes fixes against a control',
    description: 'Sniffdog is an AI SRE agent for Kubernetes. It investigates incidents and tests fixes on a copy of the workload against an unchanged control copy. Open source.',
    render: () => <Home />,
  },
  {
    updated: '2026-11-26',
    path: '/docs', kind: 'doc', crumb: 'Docs',
    title: 'Sniffdog docs: install, integrations and CLI reference',
    description: 'Install Sniffdog, connect Claude Code, Cursor and other AI agents, and learn how Sniffdog tests a Kubernetes fix on a control copy.',
    render: (p) => <DocsHome path={p} />,
  },
  {
    updated: '2026-11-26',
    path: '/docs/install', kind: 'doc', crumb: 'Install and first run',
    title: 'Install Sniffdog on macOS, Linux and Windows',
    description: 'Install the Sniffdog CLI with one command, connect a model API key and run your first Kubernetes investigation in about five minutes.',
    render: (p) => <InstallDoc path={p} />,
  },
  {
    updated: '2026-11-26',
    path: '/docs/claude-code', kind: 'doc', crumb: 'Claude Code',
    title: 'Claude Code plugin for verifying Kubernetes fixes',
    description: 'The Sniffdog plugin for Claude Code tests Claude’s Kubernetes fixes against a control copy and flags kubectl and Helm write commands run from Claude’s shell.',
    render: (p) => <ClaudeCodeDoc path={p} />,
  },
  {
    updated: '2026-12-05',
    path: '/docs/mcp', kind: 'doc', crumb: 'Cursor, VS Code, Codex and more',
    title: 'Kubernetes MCP server for Cursor, VS Code, Codex, Gemini CLI and more',
    description: 'Add Sniffdog as an MCP server in Cursor, VS Code, Windsurf, OpenAI Codex, Gemini CLI, Cline or Zed to submit Kubernetes fixes for verification and read the results.',
    render: (p) => <McpDoc path={p} />,
  },
  {
    updated: '2026-11-26',
    path: '/docs/verification', kind: 'doc', crumb: 'How verification works',
    title: 'How Sniffdog verifies fixes with control copies',
    description: 'Sniffdog tests each Kubernetes fix on a copy of the workload next to an unchanged control under the same traffic, using a sequential statistical test.',
    render: (p) => <VerificationDoc path={p} />,
  },
  {
    updated: '2026-11-26',
    path: '/docs/memory', kind: 'doc', crumb: 'Memory',
    title: 'AI SRE agent memory: fix history and notes',
    description: 'Sniffdog remembers every fix and its verdict, and keeps notes about your systems per cluster. Stored on your machine, with secrets redacted.',
    render: (p) => <MemoryDoc path={p} />,
  },
  {
    updated: '2026-12-05',
    path: '/docs/cli', kind: 'doc', crumb: 'CLI reference',
    title: 'Sniffdog CLI reference: commands and environment variables',
    description: 'Every Sniffdog command, from the on-call agent and fix tracking to agent verification and teams, plus the environment variables the CLI reads.',
    render: (p) => <CliDoc path={p} />,
  },
  {
    updated: '2026-12-05',
    path: '/features', kind: 'page',
    title: 'Sniffdog features: investigation, verification and receipts',
    description: 'Everything in Sniffdog: Kubernetes incident investigation, fix verification against a control, fix tracking with tamper-evident receipts, memory, GitOps, and verification for AI agents.',
    render: () => <Features />,
  },
  {
    updated: '2026-12-05',
    path: '/guides', kind: 'guide', crumb: 'Guides',
    title: 'Guides: AI SRE agents, verifying fixes and Kubernetes safety',
    description: 'Practical guides on AI SRE agents, verifying that a Kubernetes fix worked, and using Claude Code with Kubernetes safely.',
    render: () => <GuidesHome />,
  },
  {
    updated: '2026-11-26',
    path: '/guides/what-is-an-ai-sre-agent', kind: 'guide', crumb: 'What is an AI SRE agent?',
    title: 'What is an AI SRE agent? How they work and what to require',
    description: 'What an AI SRE agent does, why correct diagnoses still lead to wrong fixes, and a checklist to apply before letting one change production.',
    render: (p) => <WhatIsAiSre path={p} />,
  },
  {
    updated: '2026-11-26',
    path: '/guides/verify-kubernetes-fix', kind: 'guide', crumb: 'Verify a Kubernetes fix',
    title: 'How to verify that a Kubernetes fix actually worked',
    description: 'Why before-and-after metrics mislead, and how to test a Kubernetes fix against an unchanged control copy with Prometheus, dry runs and guardrails.',
    render: (p) => <VerifyFix path={p} />,
  },
  {
    updated: '2026-12-05',
    path: '/guides/claude-code-kubernetes', kind: 'guide', crumb: 'Claude Code and Kubernetes',
    title: 'Using Claude Code with Kubernetes safely',
    description: 'Give Claude Code read-only cluster access, guard kubectl and Helm changes with a hook, dry-run every change and test fixes on a copy.',
    render: (p) => <ClaudeCodeK8s path={p} />,
  },
  {
    updated: '2026-12-05',
    path: '/pricing', kind: 'page',
    title: 'Sniffdog pricing: free and open source, Team plan $199 a month',
    description: 'Sniffdog is free and open source under Apache-2.0. The Team plan is $199 a month for 10 people, with a free 14-day trial and no card needed.',
    render: () => <Pricing />,
  },
  {
    updated: '2026-12-05',
    path: '/privacy', kind: 'page',
    title: 'Privacy Policy | Sniffdog',
    description: 'What Sniffdog collects, what it never collects, and how to turn off usage statistics or delete your data. No cluster data, logs, prompts or code are ever sent to us.',
    render: () => <Privacy />,
  },
  {
    updated: '2026-12-05',
    path: '/terms', kind: 'page',
    title: 'License and terms: Sniffdog, Apache-2.0',
    description: 'Sniffdog is open source under the Apache License 2.0. The license, the name and logo, your data and paid plans.',
    render: () => <Terms />,
  },
  {
    updated: '2026-12-05',
    path: '/refunds', kind: 'page',
    title: 'Refund policy | Sniffdog',
    description: 'Team plan refunds: a free 14-day trial without a card, then a full refund within 14 days of your first payment, no questions.',
    render: () => <Refunds />,
  },
  {
    updated: '2026-11-26',
    path: '/404', kind: 'error',
    title: 'Page not found | Sniffdog',
    description: 'This page does not exist.',
    render: () => <NotFound />,
  },
];

export function findRoute(path: string): Route {
  const clean = path.replace(/\/index\.html$/, '').replace(/\/+$/, '') || '/';
  return ROUTES.find((r) => r.path === clean) ?? ROUTES[ROUTES.length - 1];
}
