import { useState } from 'react';
import { FileCode2, RotateCcw } from 'lucide-react';

const ACTION_BADGE = {
  create: { label: 'A', cls: 'text-emerald-400' },
  update: { label: 'M', cls: 'text-amber-400' },
  delete: { label: 'D', cls: 'text-rose-400' },
  rename: { label: 'R', cls: 'text-sky-400' },
};

function DiffBar({ additions = 0, deletions = 0 }) {
  const total = additions + deletions;
  if (total === 0) return <span className="h-1 w-10 rounded-full bg-slate-700 inline-block" />;
  const addPct = Math.max(additions > 0 ? 15 : 0, Math.round((additions / total) * 100));
  const delPct = deletions > 0 ? 100 - addPct : 0;
  return (
    <span className="inline-flex h-1 w-12 overflow-hidden rounded-full bg-slate-800 shrink-0">
      {additions > 0 && <span style={{ width: `${addPct}%` }} className="bg-emerald-500" />}
      {deletions > 0 && <span style={{ width: `${delPct}%` }} className="bg-rose-500" />}
    </span>
  );
}

/**
 * Claude Code-style inline change summary card displayed inside the AI chat stream.
 * Renders real server-computed diff statistics (never AI estimates).
 */
export default function InlineChangeCard({
  files = [],
  diffStats = null,
  canUndo = false,
  onViewChanges,
  onSelectFile,
  onUndo,
}) {
  const [expanded, setExpanded] = useState(false);

  const statMap = new Map((diffStats?.files || []).map((f) => [f.path, f]));
  const items =
    diffStats?.files?.length > 0
      ? diffStats.files
      : (files || []).map((f) =>
          typeof f === 'string'
            ? { path: f, action: 'update', additions: 0, deletions: 0 }
            : f
        );
  if (items.length === 0) return null;

  const totalAdds = diffStats?.total_additions ?? items.reduce((s, f) => s + (f.additions || 0), 0);
  const totalDels = diffStats?.total_deletions ?? items.reduce((s, f) => s + (f.deletions || 0), 0);
  const visible = expanded ? items : items.slice(0, 3);
  const hiddenCount = Math.max(0, items.length - 3);

  return (
    <div className="mt-2.5 rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/90 dark:bg-slate-900/80 overflow-hidden text-[11px]">
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 border-b border-slate-200/80 dark:border-slate-800">
        <div className="flex items-center gap-2 min-w-0">
          <span className="font-semibold text-slate-800 dark:text-slate-100">
            Changed {items.length} file{items.length === 1 ? '' : 's'}
          </span>
          <span className="font-mono text-emerald-600 dark:text-emerald-400">
            +{totalAdds.toLocaleString()}
          </span>
          <span className="font-mono text-rose-600 dark:text-rose-400">
            -{totalDels.toLocaleString()}
          </span>
          {onViewChanges && (
            <button
              type="button"
              onClick={onViewChanges}
              className="text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white underline-offset-2 hover:underline"
            >
              View changes
            </button>
          )}
        </div>
        {canUndo && onUndo && (
          <button
            type="button"
            onClick={onUndo}
            className="inline-flex items-center gap-1 rounded-md border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2 py-0.5 text-[10px] font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-700"
          >
            <RotateCcw className="h-2.5 w-2.5" /> Undo
          </button>
        )}
      </div>

      <div className="divide-y divide-slate-200/60 dark:divide-slate-800/60">
        {visible.map((item) => {
          const st = statMap.get(item.path) || item;
          const badge = ACTION_BADGE[st.action] || ACTION_BADGE.update;
          const fileName = item.path.split('/').pop();
          return (
            <button
              key={item.path}
              type="button"
              onClick={() => onSelectFile?.(item.path)}
              className="flex w-full items-center justify-between gap-2 px-3 py-1.5 text-left hover:bg-slate-100/80 dark:hover:bg-slate-800/60 transition-colors"
            >
              <span className="flex items-center gap-1.5 min-w-0 font-mono text-[11px] text-slate-700 dark:text-slate-200">
                <FileCode2 className="h-3 w-3 shrink-0 text-slate-400" />
                <span className="truncate" title={item.path}>
                  {fileName}
                </span>
                <span className={`font-bold text-[10px] ${badge.cls}`}>{badge.label}</span>
              </span>
              <DiffBar additions={st.additions || 0} deletions={st.deletions || 0} />
            </button>
          );
        })}
      </div>

      {hiddenCount > 0 && (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="w-full border-t border-slate-200/60 dark:border-slate-800/60 px-3 py-1 text-left text-[10px] text-slate-500 dark:text-slate-400 hover:bg-slate-100/60 dark:hover:bg-slate-800/40"
        >
          {expanded ? 'Show less' : `Show ${hiddenCount} more`}
        </button>
      )}
    </div>
  );
}
