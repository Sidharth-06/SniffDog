import { useState } from 'react';

/**
 * The same traffic drop, read two ways. Before/after credits the fix with the drop; the control copy
 * shows the drop happened to everything, so the fix did nothing.
 */

const W = 640;
const H = 220;
const P = { l: 16, r: 16, t: 18, b: 28 };
const x = (u: number) => P.l + u * (W - P.l - P.r);
const y = (v: number) => P.t + ((100 - v) / 70) * (H - P.t - P.b); // 30..100
const FIX = 0.42;
const DROP = 0.5; // traffic falls for everyone here, a little after the fix

function line(level: (u: number) => number, seed: number) {
  const pts: string[] = [];
  for (let i = 0; i <= 90; i++) {
    const u = i / 90;
    const n = Math.sin(u * 41 + seed) * 1.1 + Math.sin(u * 17 + seed * 2) * 0.7;
    pts.push(`${x(u).toFixed(1)},${y(level(u) + n).toFixed(1)}`);
  }
  return `M${pts.join(' L')}`;
}

const traffic = (u: number) => (u < DROP ? 88 : 88 - 38 * Math.min(1, (u - DROP) / 0.08));
const production = line(traffic, 0.6);
const fixedCopy = line(traffic, 2.9);
const controlCopy = line(traffic, 5.3);

export function TwoReadings() {
  const [reading, setReading] = useState<'before-after' | 'control'>('before-after');
  const ba = reading === 'before-after';
  return (
    <figure className="readings">
      <div className="switch" role="group" aria-label="How to read the result">
        <button type="button" aria-pressed={ba} onClick={() => setReading('before-after')}>Before and after</button>
        <button type="button" aria-pressed={!ba} onClick={() => setReading('control')}>Against a control copy</button>
      </div>
      <svg viewBox={`0 0 ${W} ${H}`} role="img"
        aria-label={ba ? 'One line: latency drops after the fix, so before/after calls it fixed'
          : 'Two copies drop together after the fix, so the control shows the fix had no effect'}>
        <rect x={P.l} y={P.t} width={W - P.l - P.r} height={H - P.t - P.b} className="paper" />
        <line x1={x(FIX)} x2={x(FIX)} y1={P.t} y2={H - P.b} className="mark" />
        <text x={x(FIX) + 6} y={P.t + 14} className="mark-label">fix</text>
        <text x={x(DROP) + 6} y={H - P.b - 8} className="axis">traffic drops for all copies</text>
        {ba ? (
          <path d={production} className="pen pen-fixed static" />
        ) : (
          <>
            <path d={controlCopy} className="pen pen-control static" />
            <path d={fixedCopy} className="pen pen-fixed static" />
          </>
        )}
      </svg>
      <figcaption className={ba ? 'wrong' : 'right'}>
        {ba
          ? <><strong>Before and after: fixed, latency down 43%.</strong> The drop came from lower traffic, not from the fix.</>
          : <><strong>Against a control: no effect.</strong> Both copies fell by the same amount, so the fix made no difference.</>}
      </figcaption>
    </figure>
  );
}
