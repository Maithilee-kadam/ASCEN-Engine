import { useId, useMemo, useState } from 'react';
import { BarChart3, Check, Copy, GitFork } from 'lucide-react';

function CopySmall({ text }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        } catch {
          // ignore clipboard errors
        }
      }}
      className="inline-flex items-center gap-1 rounded bg-slate-800 hover:bg-slate-700 px-2 py-0.5 text-[10px] text-slate-200"
      aria-label="Copy block"
    >
      {copied ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
      {copied ? 'Copied' : 'Copy'}
    </button>
  );
}

/**
 * Pure-SVG responsive bar/line chart renderer for ```chart JSON blocks.
 * Zero external dependencies, zero innerHTML, never fabricates data.
 */
export function ChartBlock({ raw }) {
  const [showRaw, setShowRaw] = useState(false);

  const parsed = useMemo(() => {
    try {
      const obj = JSON.parse(raw);
      if (!obj || typeof obj !== 'object') return null;
      const labels = Array.isArray(obj.labels) ? obj.labels.map(String) : [];
      const values = Array.isArray(obj.values) ? obj.values.map((v) => Number(v)) : [];
      if (!labels.length || labels.length !== values.length || values.some((v) => !Number.isFinite(v))) {
        return null;
      }
      return {
        type: obj.type === 'line' ? 'line' : 'bar',
        title: typeof obj.title === 'string' ? obj.title : 'Chart',
        unit: typeof obj.unit === 'string' ? obj.unit : '',
        labels: labels.slice(0, 24),
        values: values.slice(0, 24),
      };
    } catch {
      return null;
    }
  }, [raw]);

  if (!parsed) {
    return (
      <div className="my-3 overflow-hidden rounded-2xl border border-slate-200 dark:border-slate-700 bg-slate-950 text-slate-100">
        <div className="flex items-center justify-between border-b border-slate-800 bg-slate-900 px-3.5 py-1.5 text-[11px]">
          <span className="font-mono text-amber-300">chart (invalid JSON)</span>
          <CopySmall text={raw} />
        </div>
        <pre className="m-0 overflow-x-auto p-3 text-xs font-mono">{raw}</pre>
      </div>
    );
  }

  const maxVal = Math.max(...parsed.values, 0);
  const minVal = Math.min(...parsed.values, 0);
  const range = Math.max(maxVal - minVal, 1);
  const width = 520;
  const height = 210;
  const padL = 44;
  const padR = 18;
  const padT = 18;
  const padB = 38;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;
  const count = parsed.values.length;
  const stepX = plotW / Math.max(count, 1);
  const yFor = (v) => padT + plotH - ((v - minVal) / range) * plotH;

  return (
    <div
      data-testid="chart-block"
      className="my-3 overflow-hidden rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 shadow-sm"
    >
      <div className="flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-900 px-3.5 py-2 text-[11px]">
        <span className="inline-flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
          <BarChart3 className="h-3.5 w-3.5 text-violet-500" />
          {parsed.title}
          {parsed.unit ? <span className="font-normal text-slate-400">({parsed.unit})</span> : null}
        </span>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => setShowRaw((s) => !s)}
            className="rounded border border-slate-300 dark:border-slate-700 px-2 py-0.5 text-[10px] text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800"
          >
            {showRaw ? 'Visual' : 'Data'}
          </button>
          <CopySmall text={raw} />
        </div>
      </div>

      {showRaw ? (
        <pre className="m-0 overflow-x-auto bg-slate-950 p-3 text-xs font-mono text-slate-200">{raw}</pre>
      ) : (
        <div className="p-3 overflow-x-auto">
          <svg viewBox={`0 0 ${width} ${height}`} className="w-full max-w-[560px] h-auto" role="img" aria-label={parsed.title}>
            {[0, 0.25, 0.5, 0.75, 1].map((t) => {
              const y = padT + plotH * t;
              const val = maxVal - range * t;
              return (
                <g key={t}>
                  <line x1={padL} y1={y} x2={width - padR} y2={y} stroke="currentColor" className="text-slate-200 dark:text-slate-800" strokeDasharray="3 3" />
                  <text x={padL - 6} y={y + 3} textAnchor="end" fontSize="9" className="fill-slate-400 font-mono">
                    {Math.abs(val) >= 1000 ? `${(val / 1000).toFixed(1)}k` : Number(val.toFixed(1))}
                  </text>
                </g>
              );
            })}
            {parsed.type === 'bar' ? (
              parsed.values.map((v, i) => {
                const bw = Math.max(10, Math.min(44, stepX * 0.62));
                const x = padL + i * stepX + (stepX - bw) / 2;
                const y0 = yFor(Math.max(minVal, 0));
                const y1 = yFor(v);
                const top = Math.min(y0, y1);
                const bh = Math.max(2, Math.abs(y0 - y1));
                return (
                  <g key={i}>
                    <rect x={x} y={top} width={bw} height={bh} rx="4" className="fill-violet-500 dark:fill-sky-500 opacity-90 hover:opacity-100">
                      <title>{`${parsed.labels[i]}: ${v}${parsed.unit ? ' ' + parsed.unit : ''}`}</title>
                    </rect>
                    <text x={x + bw / 2} y={Math.max(10, top - 4)} textAnchor="middle" fontSize="9" className="fill-slate-600 dark:fill-slate-300 font-mono">
                      {v}
                    </text>
                    <text x={x + bw / 2} y={height - 14} textAnchor="middle" fontSize="9" className="fill-slate-500 dark:fill-slate-400">
                      {parsed.labels[i].slice(0, 10)}
                    </text>
                  </g>
                );
              })
            ) : (
              <>
                <polyline
                  fill="none"
                  strokeWidth="2.5"
                  className="stroke-violet-500 dark:stroke-sky-400"
                  points={parsed.values
                    .map((v, i) => `${padL + i * stepX + stepX / 2},${yFor(v)}`)
                    .join(' ')}
                />
                {parsed.values.map((v, i) => {
                  const cx = padL + i * stepX + stepX / 2;
                  const cy = yFor(v);
                  return (
                    <g key={i}>
                      <circle cx={cx} cy={cy} r="4" className="fill-violet-600 dark:fill-sky-400">
                        <title>{`${parsed.labels[i]}: ${v}${parsed.unit ? ' ' + parsed.unit : ''}`}</title>
                      </circle>
                      <text x={cx} y={Math.max(10, cy - 8)} textAnchor="middle" fontSize="9" className="fill-slate-600 dark:fill-slate-300 font-mono">
                        {v}
                      </text>
                      <text x={cx} y={height - 14} textAnchor="middle" fontSize="9" className="fill-slate-500 dark:fill-slate-400">
                        {parsed.labels[i].slice(0, 10)}
                      </text>
                    </g>
                  );
                })}
              </>
            )}
          </svg>
        </div>
      )}
    </div>
  );
}

function wrapNodeLabel(label, maxCharsPerLine = 26, maxLines = 3) {
  const words = String(label || '').trim().split(/\s+/).filter(Boolean);
  if (!words.length) return [''];
  const lines = [];
  let current = '';
  for (const w of words) {
    if (!current) {
      current = w;
    } else if (current.length + 1 + w.length <= maxCharsPerLine) {
      current = `${current} ${w}`;
    } else {
      lines.push(current);
      if (lines.length === maxLines - 1) {
        current = w;
        break;
      }
      current = w;
    }
  }
  const usedWords = lines.join(' ').split(/\s+/).filter(Boolean).length;
  const remaining = words.slice(usedWords).join(' ');
  if (remaining) {
    lines.push(
      remaining.length > maxCharsPerLine + 4
        ? `${remaining.slice(0, maxCharsPerLine + 1)}…`
        : remaining
    );
  } else if (current && lines.length < maxLines) {
    lines.push(current);
  }
  return lines.slice(0, maxLines);
}

function parseSimpleFlowchart(src) {
  const lines = String(src || '')
    .trim()
    .split(/\r?\n/)
    .map((l) => l.trim().replace(/;+\s*$/, ''))
    .filter(Boolean);
  if (!lines.length) return null;
  const head = lines[0];
  const m = head.match(/^(?:flowchart|graph)\s+(LR|RL|TD|TB|BT)\b/i);
  if (!m) return null;
  const dir = m[1].toUpperCase();
  const isHorizontal = dir === 'LR' || dir === 'RL';
  const nodes = new Map();
  const edges = [];

  const stripClassSuffix = (token) => token.replace(/:::[A-Za-z0-9_-]+/g, '').trim();

  const registerNode = (token) => {
    const clean = stripClassSuffix(token);
    if (!clean) return null;
    const nm = clean.match(
      /^([A-Za-z0-9_.-]+)(?:\s*(?:\(\["([^"]+)"\]\)|\(\[([^\]]+)\]\)|\(\("([^"]+)"\)\)|\(\(([^)]+)\)\)|\["([^"]+)"\]|\[([^\]]+)\]|\("([^"]+)"\)|\(([^)]+)\)|\{"([^"]+)"\}|\{([^}]+)\}))?$/
    );
    if (!nm) return null;
    const id = nm[1];
    const rawLabel = nm[2] || nm[3] || nm[4] || nm[5] || nm[6] || nm[7] || nm[8] || nm[9] || nm[10] || nm[11];
    const label = (rawLabel ? rawLabel.replace(/<br\s*\/?>/gi, ' ') : id).trim();
    if (!nodes.has(id)) nodes.set(id, { id, label });
    else if (rawLabel) nodes.get(id).label = label;
    return id;
  };

  for (const ln of lines.slice(1)) {
    if (
      ln.startsWith('%%') ||
      ln.startsWith('classDef') ||
      ln.startsWith('class ') ||
      ln.startsWith('style ') ||
      ln.startsWith('linkStyle') ||
      ln === 'end'
    ) {
      continue;
    }
    const subMatch = ln.match(/^subgraph\s+([A-Za-z0-9_.-]+)\s*(?:\["([^"]+)"\]|\[([^\]]+)\])?/i);
    if (subMatch) {
      const subId = subMatch[1];
      const subLabel = (subMatch[2] || subMatch[3] || subId).trim();
      if (!nodes.has(subId)) nodes.set(subId, { id: subId, label: subLabel });
      else if (subMatch[2] || subMatch[3]) nodes.get(subId).label = subLabel;
      continue;
    }
    if (/^subgraph\b/i.test(ln) || /^direction\b/i.test(ln)) continue;

    // Arrow lines (also supports `A -- label --> B` and `A -->|label| B`)
    const normalizedArrowLine = ln.replace(/\s*--\s*([^->|]+?)\s*-->\s*/g, ' -->|$1| ');
    const parts = normalizedArrowLine.split(/\s*(?:-->|---|\-\.->|==>)\s*/);
    if (parts.length < 2) {
      // Standalone node label declaration like: A["Artificial Intelligence (AI)"]
      registerNode(ln);
      continue;
    }
    for (let i = 0; i < parts.length - 1; i++) {
      let left = parts[i];
      let right = parts[i + 1];
      let edgeLabel = '';
      const lm = right.match(/^\|([^|]+)\|\s*(.+)$/);
      if (lm) {
        edgeLabel = lm[1].trim();
        right = lm[2];
      }
      const a = registerNode(left);
      const b = registerNode(right);
      if (a && b) edges.push({ from: a, to: b, label: edgeLabel });
    }
  }
  if (!nodes.size || !edges.length || nodes.size > 16) return null;
  return { isHorizontal, nodes: Array.from(nodes.values()), edges };
}

/**
 * Safe Mermaid diagram block with pure-SVG flowchart preview + Source/Copy toggle.
 * Never uses innerHTML or external CDN scripts.
 */
export function MermaidBlock({ raw }) {
  const flow = useMemo(() => parseSimpleFlowchart(raw), [raw]);
  const [showSource, setShowSource] = useState(!flow);
  const arrowId = useId().replace(/:/g, '');

  const renderFlowSvg = () => {
    if (!flow) return null;
    const lineH = 14;
    const padX = 16;
    const padY = 12;
    const wrapped = flow.nodes.map((n) => ({
      ...n,
      lines: wrapNodeLabel(n.label, flow.isHorizontal ? 20 : 28, 3),
    }));
    const longestChars = Math.max(
      12,
      ...wrapped.flatMap((n) => n.lines.map((l) => l.length))
    );
    const boxW = Math.min(280, Math.max(flow.isHorizontal ? 130 : 180, Math.round(longestChars * 6.8) + padX * 2));
    const heights = wrapped.map((n) => Math.max(40, n.lines.length * lineH + padY * 2));
    const gap = flow.isHorizontal ? 34 : 28;
    const pos = new Map();

    if (flow.isHorizontal) {
      const maxH = Math.max(...heights);
      wrapped.forEach((n, idx) => {
        pos.set(n.id, { x: 16 + idx * (boxW + gap), y: 18 + (maxH - heights[idx]) / 2, h: heights[idx], lines: n.lines });
      });
      var svgW = 32 + wrapped.length * boxW + (wrapped.length - 1) * gap;
      var svgH = maxH + 36;
    } else {
      let curY = 16;
      wrapped.forEach((n, idx) => {
        pos.set(n.id, { x: 18, y: curY, h: heights[idx], lines: n.lines });
        curY += heights[idx] + gap;
      });
      var svgW = boxW + 36;
      var svgH = curY - gap + 16;
    }

    return (
      <div className="p-4 overflow-x-auto bg-white dark:bg-slate-950/60">
        <svg
          viewBox={`0 0 ${svgW} ${svgH}`}
          className={flow.isHorizontal ? 'max-w-full h-auto mx-auto block' : 'w-full max-w-[340px] h-auto mx-auto block'}
          role="img"
          aria-label="Mermaid flowchart"
        >
          <defs>
            <marker id={`ascen-arrow-${arrowId}`} markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
              <path d="M0,0 L8,4 L0,8 Z" className="fill-indigo-500 dark:fill-sky-400" />
            </marker>
          </defs>
          {flow.edges.map((e, i) => {
            const a = pos.get(e.from);
            const b = pos.get(e.to);
            if (!a || !b) return null;
            const x1 = flow.isHorizontal ? a.x + boxW : a.x + boxW / 2;
            const y1 = flow.isHorizontal ? a.y + a.h / 2 : a.y + a.h;
            const x2 = flow.isHorizontal ? b.x : b.x + boxW / 2;
            const y2 = flow.isHorizontal ? b.y + b.h / 2 : b.y;
            return (
              <g key={i}>
                <line
                  x1={x1}
                  y1={y1}
                  x2={x2}
                  y2={y2}
                  strokeWidth="1.75"
                  className="stroke-indigo-500 dark:stroke-sky-400"
                  markerEnd={`url(#ascen-arrow-${arrowId})`}
                />
                {e.label && (
                  <text
                    x={(x1 + x2) / 2 + (flow.isHorizontal ? 0 : 8)}
                    y={(y1 + y2) / 2 - (flow.isHorizontal ? 6 : -3)}
                    textAnchor={flow.isHorizontal ? 'middle' : 'start'}
                    fontSize="10"
                    className="fill-amber-700 dark:fill-amber-300 font-medium"
                  >
                    {e.label.slice(0, 18)}
                  </text>
                )}
              </g>
            );
          })}
          {wrapped.map((n) => {
            const p = pos.get(n.id);
            const textStartY = p.y + (p.h - (p.lines.length - 1) * lineH) / 2 + 4;
            return (
              <g key={n.id}>
                <rect
                  x={p.x}
                  y={p.y}
                  width={boxW}
                  height={p.h}
                  rx="10"
                  className="fill-indigo-50/70 dark:fill-slate-900 stroke-indigo-300 dark:stroke-violet-400/80"
                  strokeWidth="1.5"
                />
                <text
                  x={p.x + boxW / 2}
                  y={textStartY}
                  textAnchor="middle"
                  fontSize="11.5"
                  className="fill-slate-800 dark:fill-slate-100 font-medium"
                >
                  {p.lines.map((lineText, li) => (
                    <tspan key={li} x={p.x + boxW / 2} dy={li === 0 ? 0 : lineH}>
                      {lineText}
                    </tspan>
                  ))}
                </text>
              </g>
            );
          })}
        </svg>
      </div>
    );
  };

  return (
    <div
      data-testid="mermaid-block"
      className="my-3 overflow-hidden rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-800 dark:text-slate-100 shadow-sm"
    >
      <div className="flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-900/90 px-3.5 py-2 text-[11px]">
        <span className="inline-flex items-center gap-1.5 font-mono font-medium uppercase tracking-wide text-indigo-600 dark:text-violet-300">
          <GitFork className="h-3.5 w-3.5" />
          Diagram (Mermaid)
        </span>
        <div className="flex items-center gap-1.5">
          {flow && (
            <button
              type="button"
              onClick={() => setShowSource((s) => !s)}
              className="rounded border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 hover:bg-slate-100 dark:hover:bg-slate-700 px-2 py-0.5 text-[10px] text-slate-600 dark:text-slate-200"
            >
              {showSource ? 'Visual' : 'Source'}
            </button>
          )}
          <CopySmall text={raw} />
        </div>
      </div>
      {showSource ? (
        <pre className="m-0 overflow-x-auto bg-slate-950 p-3.5 text-xs leading-relaxed font-mono text-slate-100">
          {raw}
        </pre>
      ) : (
        renderFlowSvg()
      )}
    </div>
  );
}
