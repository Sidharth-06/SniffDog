import { useState, type ReactNode } from 'react';

export function CopyButton({ text }: { text: string }) {
  const [done, setDone] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setDone(true);
      window.setTimeout(() => setDone(false), 1500);
    } catch { /* clipboard unavailable: leave the button as is */ }
  };
  return (
    <button type="button" className="copy" onClick={copy}>
      {done ? 'Copied' : 'Copy'}
    </button>
  );
}

/** A command or a config block, labelled, with its own Copy button. */
export function Code({ label, code, children }: { label: string; code: string; children?: ReactNode }) {
  return (
    <div className="console snippet">
      <div className="console-head">
        <span>{label}</span>
        <CopyButton text={code} />
      </div>
      <pre><code>{children ?? code}</code></pre>
    </div>
  );
}

/** Two recorder traces: they run together, then the fixed one parts from the control. */
export function Logo({ size = 24 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true" className="logo">
      <rect x="0.75" y="0.75" width="22.5" height="22.5" rx="4" fill="var(--paper)" stroke="var(--ink)" strokeWidth="1.5" />
      <path d="M3.5 9.5 H10 L13 9.5 H20.5" fill="none" stroke="var(--control)" strokeWidth="1.8" strokeLinecap="round" />
      <path d="M3.5 9.5 H10 C12 9.5 12.5 16 15 16 H20.5" fill="none" stroke="var(--pen)" strokeWidth="2.2" strokeLinecap="round" />
    </svg>
  );
}
