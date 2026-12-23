import { useMemo, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeHighlight from 'rehype-highlight';
import { Check, Copy, FileCode2 } from 'lucide-react';

function CopyButton({ text }) {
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
      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] text-slate-300 hover:bg-slate-700"
      aria-label="Copy code"
    >
      {copied ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
      {copied ? 'Copied' : 'Copy'}
    </button>
  );
}

function extractText(node) {
  if (node == null || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(extractText).join('');
  if (node?.props?.children != null) return extractText(node.props.children);
  return '';
}

export default function WorkspaceAgentMessage({
  content,
  workspaceFiles = [],
  onOpenFile,
}) {
  const fileSet = useMemo(
    () => new Set((workspaceFiles || []).map((f) => f.path)),
    [workspaceFiles]
  );

  const byBasename = useMemo(() => {
    const map = new Map();
    for (const f of workspaceFiles || []) {
      const base = f.path.split('/').pop();
      if (!map.has(base)) map.set(base, []);
      map.get(base).push(f.path);
    }
    return map;
  }, [workspaceFiles]);

  const resolveRealPath = (raw) => {
    const cleaned = String(raw || '').trim().replace(/^`+|`+$/g, '').replace(/^\.\//, '');
    if (!cleaned) return null;
    // Handle optional :line suffix (e.g. app/main.py:42)
    const match = cleaned.match(/^(.+?)(?::(\d+))?$/);
    const candidate = match ? match[1] : cleaned;
    const line = match && match[2] ? Number(match[2]) : null;
    if (fileSet.has(candidate)) return { path: candidate, line };
    if (byBasename.get(candidate)?.length === 1) {
      return { path: byBasename.get(candidate)[0], line };
    }
    return null;
  };

  const components = useMemo(
    () => ({
      pre: ({ children }) => {
        const text = extractText(children).replace(/\n$/, '');
        return (
          <div className="my-2 overflow-hidden rounded-xl border border-slate-700/80 bg-slate-950 text-slate-100">
            <div className="flex items-center justify-between border-b border-slate-800 bg-slate-900 px-2.5 py-1 text-[10px] text-slate-400">
              <span>code</span>
              <CopyButton text={text} />
            </div>
            <pre className="overflow-x-auto p-2.5 text-[11px] leading-relaxed font-mono m-0">
              {children}
            </pre>
          </div>
        );
      },
      code: ({ className, children, ...props }) => {
        const isBlock = typeof className === 'string' && /(?:language-|hljs)/.test(className);
        if (isBlock) {
          return (
            <code className={className} {...props}>
              {children}
            </code>
          );
        }
        const raw = extractText(children);
        const resolved = onOpenFile ? resolveRealPath(raw) : null;
        if (resolved) {
          return (
            <button
              type="button"
              onClick={() => onOpenFile(resolved.path, resolved.line)}
              title={`Open ${resolved.path}${resolved.line ? ` at line ${resolved.line}` : ''}`}
              className="inline-flex items-center gap-1 rounded bg-sky-100 dark:bg-sky-950/70 px-1.5 py-0.5 font-mono text-[11px] text-blue-700 dark:text-sky-300 hover:underline"
            >
              <FileCode2 className="h-2.5 w-2.5 shrink-0" />
              {raw}
            </button>
          );
        }
        return (
          <code className="rounded bg-slate-200/70 dark:bg-slate-800 px-1 py-0.5 font-mono text-[11px]">
            {children}
          </code>
        );
      },
      p: ({ children }) => <p className="my-1 first:mt-0 last:mb-0">{children}</p>,
      ul: ({ children }) => <ul className="my-1 list-disc pl-4 space-y-0.5">{children}</ul>,
      ol: ({ children }) => <ol className="my-1 list-decimal pl-4 space-y-0.5">{children}</ol>,
      strong: ({ children }) => <strong className="font-semibold">{children}</strong>,
    }),
    [fileSet, byBasename, onOpenFile] // eslint-disable-line react-hooks/exhaustive-deps
  );

  return (
    <div className="break-words leading-relaxed">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        rehypePlugins={[[rehypeHighlight, { detect: false, ignoreMissing: true }]]}
        components={components}
      >
        {String(content || '')}
      </ReactMarkdown>
    </div>
  );
}
