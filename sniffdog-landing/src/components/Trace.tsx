/**
 * The hero: a strip chart that records a fix being proven. Two copies of the service take the same
 * traffic; at the mark the fix goes into one of them; the lines part; the verdict is stamped.
 * The whole figure is an illustration, not a measurement: the levels, the trace and the interval are made up
 * to show the shape of a result. The metric is an error rate rather than memory as a share of the limit,
 * because raising a memory limit lowers that share by construction, so it would prove nothing.
 */

import type { ReactElement } from 'react';

const W = 960;
const H = 380;
const PAD = { l: 56, r: 150, t: 28, b: 44 };
const X0 = PAD.l;
const X1 = W - PAD.r;
const FIX_AT = 0.36; // where the fix goes in, as a share of the plot width

const y = (pct: number) => PAD.t + ((6 - pct) / 6) * (H - PAD.t - PAD.b); // 0%..6% of requests failing
const x = (u: number) => X0 + u * (X1 - X0);

function wobble(u: number, seed: number) {
  return Math.sin(u * 37 + seed) * 0.9 + Math.sin(u * 91 + seed * 2) * 0.5 + Math.sin(u * 13 + seed * 3) * 0.6;
}

function path(level: (u: number) => number, seed: number) {
  const pts: string[] = [];
  for (let i = 0; i <= 160; i++) {
    const u = i / 160;
    pts.push(`${x(u).toFixed(1)},${y(level(u) + wobble(u, seed) * 0.07).toFixed(1)}`);
  }
  return `M${pts.join(' L')}`;
}

const CONTROL = 4.6;
const FIXED = 2.7;
const ease = (t: number) => 1 - (1 - t) ** 3;

const controlPath = path(() => CONTROL, 1.7);
const fixedPath = path((u) => (u < FIX_AT ? CONTROL : CONTROL - (CONTROL - FIXED) * ease(Math.min(1, (u - FIX_AT) / 0.22))), 4.1);

export function Trace() {
  const grid: ReactElement[] = [];
  for (let gx = X0; gx <= X1 + 0.1; gx += (X1 - X0) / 20) {
    grid.push(<line key={`x${gx}`} x1={gx} x2={gx} y1={PAD.t} y2={H - PAD.b} className={Math.round((gx - X0) / ((X1 - X0) / 20)) % 5 === 0 ? 'g-major' : 'g-minor'} />);
  }
  for (let p = 0; p <= 6; p += 1) {
    grid.push(<line key={`y${p}`} x1={X0} x2={X1} y1={y(p)} y2={y(p)} className={p % 2 === 0 ? 'g-major' : 'g-minor'} />);
  }
  return (
    <figure className="trace">
      <svg viewBox={`0 0 ${W} ${H}`} role="img"
        aria-labelledby="trace-title trace-desc">
        <title id="trace-title">An illustrative fix proven against an unchanged copy</title>
        <desc id="trace-desc">
          Illustrative example, not a real measurement. Two copies of the service take the same traffic. The error
          rate sits at about 4.6% in both. The fix goes into one copy; its error rate falls to about 2.7% while the
          unchanged copy stays at 4.6%. Verdict: proven, the error rate fell 41% against the unchanged copy.
        </desc>
        <g className="grid">{grid}</g>
        {[0, 2, 4, 6].map((p) => (
          <text key={p} x={X0 - 10} y={y(p) + 4} className="axis" textAnchor="end">{p}%</text>
        ))}
        <text x={X0} y={H - 14} className="axis">Error rate (share of requests failing). Both copies receive the same traffic. Illustrative.</text>

        <line x1={x(FIX_AT)} x2={x(FIX_AT)} y1={PAD.t} y2={H - PAD.b} className="mark" />
        <text x={x(FIX_AT) + 8} y={PAD.t + 16} className="mark-label">fix applied to one copy</text>

        <path d={controlPath} pathLength={1} className="pen pen-control" />
        <path d={fixedPath} pathLength={1} className="pen pen-fixed" />

        <g className="readout">
          <text x={X1 + 12} y={y(CONTROL) + 5} className="lvl lvl-control">4.6%</text>
          <text x={X1 + 12} y={y(CONTROL) + 22} className="lvl-name">unchanged copy</text>
          <text x={X1 + 12} y={y(FIXED) + 5} className="lvl lvl-fixed">2.7%</text>
          <text x={X1 + 12} y={y(FIXED) + 22} className="lvl-name">copy with the fix</text>
          <line x1={X1 + 4} x2={X1 + 4} y1={y(CONTROL)} y2={y(FIXED)} className="gap" />
        </g>
      </svg>
      <figcaption className="stamp">
        <strong>Proven.</strong> Error rate fell 41% compared with the unchanged copy (95% interval 27% to 55%).
        Your deployment was not changed. Illustrative example, not a real measurement.
      </figcaption>
    </figure>
  );
}
