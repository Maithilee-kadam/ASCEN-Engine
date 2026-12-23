import { useMemo, useState } from 'react';
import {
  AlertTriangle,
  Check,
  CheckCheck,
  FileDiff,
  FolderGit2,
  GitBranch,
  Layers,
  Loader2,
  RotateCcw,
  Trash2,
  Undo2,
  X,
} from 'lucide-react';
import MonacoCodeEditor from './MonacoCodeEditor';

const ACTION_META = {
  create: { label: 'A', name: 'Added', cls: 'bg-emerald-950/70 text-emerald-300 border-emerald-800/70' },
  update: { label: 'M', name: 'Modified', cls: 'bg-amber-950/70 text-amber-300 border-amber-800/70' },
  delete: { label: 'D', name: 'Deleted', cls: 'bg-rose-950/70 text-rose-300 border-rose-800/70' },
  rename: { label: 'R', name: 'Renamed', cls: 'bg-sky-950/70 text-sky-300 border-sky-800/70' },
};

function ProportionalBar({ additions = 0, deletions = 0 }) {
  const total = additions + deletions;
  if (!total) return <span className="h-1.5 w-10 rounded-full bg-slate-800 inline-block" />;
  const addPct = Math.max(additions > 0 ? 15 : 0, Math.round((additions / total) * 100));
  const delPct = deletions > 0 ? 100 - addPct : 0;
  return (
    <span className="inline-flex h-1.5 w-12 overflow-hidden rounded-full bg-slate-800 shrink-0">
      {additions > 0 && <span style={{ width: `${addPct}%` }} className="bg-emerald-500" />}
      {deletions > 0 && <span style={{ width: `${delPct}%` }} className="bg-rose-500" />}
    </span>
  );
}

/**
 * Dedicated Right-Panel Changes Review inspired by Claude Code's workspace.
 * Uses authoritative server-computed diff statistics and Monaco DiffEditor.
 * Never auto-applies changes or triggers Git commits.
 */
export default function ChangesReviewPanel({
  workspace,
  gitStatus = null,
  selectedPath = null,
  onSelectPath,
  approvedDeletes = {},
  onToggleDeleteApproval,
  onApplyFile,
  onRejectFile,
  onApplyAll,
  onRejectAll,
  onUndo,
  busyAction = '',
  hasUnsavedDraftForPath,
}) {
  const [showLargeDiff, setShowLargeDiff] = useState(false);

  const pendingEdits = useMemo(() => {
    const staged = workspace?.staged_changes;
    if (!staged || staged.status !== 'pending') return [];
    return staged.edits || [];
  }, [workspace?.staged_changes]);

  const diffStats = workspace?.diff_stats || {};
  const statByPath = useMemo(() => {
    const map = new Map();
    for (const f of diffStats.files || []) map.set(f.path, f);
    return map;
  }, [diffStats.files]);

  const activeEdit = useMemo(() => {
    if (!pendingEdits.length) return null;
    return pendingEdits.find((e) => e.path === selectedPath) || pendingEdits[0];
  }, [pendingEdits, selectedPath]);

  const activeStats = activeEdit ? statByPath.get(activeEdit.path) || {} : {};
  const totalFiles = diffStats.total_files ?? pendingEdits.length;
  const totalAdds = diffStats.total_additions ?? 0;
  const totalDels = diffStats.total_deletions ?? 0;
  const isBusy = Boolean(busyAction);
  const activeIsLarge = Boolean(activeStats.is_large);
  const hasUnapprovedDeletes = pendingEdits.some(
    (e) => e.action === 'delete' && !approvedDeletes[e.path]
  );

  return (
    <div className="flex flex-col h-full bg-slate-950 text-slate-100 overflow-hidden">
      {/* Environment & Git header */}
      <div className="px-3 py-2.5 border-b border-slate-800 bg-slate-900/80 space-y-2 shrink-0">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 min-w-0">
            <Layers className="h-3.5 w-3.5 text-violet-400 shrink-0" />
            <span className="text-xs font-semibold truncate">{workspace?.name || 'Workspace'}</span>
          </div>
          {gitStatus?.available ? (
            <span
              title="Read-only Git branch status (separate from AI draft staging)"
              className="inline-flex items-center gap-1 rounded border border-slate-700 bg-slate-950 px-1.5 py-0.5 text-[10px] font-mono text-sky-300 shrink-0"
            >
              <GitBranch className="h-2.5 w-2.5" />
              {gitStatus.branch || 'HEAD'}
            </span>
          ) : (
            <span className="rounded border border-slate-800 bg-slate-950 px-1.5 py-0.5 text-[10px] text-slate-400 shrink-0">
              No Git repo
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-slate-400">
          <span>
            Stack:{' '}
            <strong className="text-slate-200">
              {workspace?.profile?.architecture || 'general'}
            </strong>
          </span>
          {(workspace?.profile?.languages || []).length > 0 && (
            <span className="truncate">
              {workspace.profile.languages.slice(0, 4).join(', ')}
            </span>
          )}
          {gitStatus?.available && (
            <span className="inline-flex items-center gap-1 font-mono text-slate-300">
              <FolderGit2 className="h-2.5 w-2.5 text-sky-400" />
              Git: {gitStatus.staged_count} staged · {gitStatus.unstaged_count} unstaged
            </span>
          )}
        </div>
      </div>

      {/* Changes summary bar */}
      <div className="px-3 py-2 border-b border-slate-800 bg-slate-900/40 shrink-0 space-y-2">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <FileDiff className="h-3.5 w-3.5 text-amber-400 shrink-0" />
            <span className="text-xs font-semibold">Changes</span>
            <span className="font-mono text-[11px] font-semibold text-emerald-400">
              +{totalAdds.toLocaleString()}
            </span>
            <span className="font-mono text-[11px] font-semibold text-rose-400">
              -{totalDels.toLocaleString()}
            </span>
          </div>
          <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-mono text-slate-300">
            {totalFiles} file{totalFiles === 1 ? '' : 's'}
          </span>
        </div>

        {totalFiles > 0 && (
          <div className="flex flex-wrap items-center gap-1.5 text-[10px]">
            {(diffStats.added_files || 0) > 0 && (
              <span className="rounded border border-emerald-800/60 bg-emerald-950/50 px-1.5 py-0.5 text-emerald-300">
                +{diffStats.added_files} added
              </span>
            )}
            {(diffStats.modified_files || 0) > 0 && (
              <span className="rounded border border-amber-800/60 bg-amber-950/50 px-1.5 py-0.5 text-amber-300">
                {diffStats.modified_files} modified
              </span>
            )}
            {(diffStats.deleted_files || 0) > 0 && (
              <span className="rounded border border-rose-800/60 bg-rose-950/50 px-1.5 py-0.5 text-rose-300">
                {diffStats.deleted_files} deleted
              </span>
            )}
            {(diffStats.renamed_files || 0) > 0 && (
              <span className="rounded border border-sky-800/60 bg-sky-950/50 px-1.5 py-0.5 text-sky-300">
                {diffStats.renamed_files} renamed
              </span>
            )}
          </div>
        )}

        {/* Batch action buttons */}
        <div className="flex flex-wrap items-center gap-1.5">
          {pendingEdits.length > 0 && (
            <>
              <button
                type="button"
                disabled={isBusy}
                onClick={onApplyAll}
                className="inline-flex items-center gap-1 rounded-md bg-emerald-600 hover:bg-emerald-500 px-2.5 py-1 text-[10px] font-semibold text-white disabled:opacity-50"
              >
                {busyAction === 'apply-all' ? (
                  <Loader2 className="h-3 w-3 animate-spin" />
                ) : (
                  <CheckCheck className="h-3 w-3" />
                )}
                Apply All{hasUnapprovedDeletes ? ' (review deletes)' : ''}
              </button>
              <button
                type="button"
                disabled={isBusy}
                onClick={onRejectAll}
                className="inline-flex items-center gap-1 rounded-md border border-slate-700 bg-slate-800 hover:bg-slate-700 px-2.5 py-1 text-[10px] font-medium text-slate-200 disabled:opacity-50"
              >
                <X className="h-3 w-3" /> Reject All
              </button>
            </>
          )}
          {workspace?.can_undo && (
            <button
              type="button"
              disabled={isBusy}
              onClick={onUndo}
              className="ml-auto inline-flex items-center gap-1 rounded-md border border-slate-700 bg-slate-900 hover:bg-slate-800 px-2 py-1 text-[10px] font-medium text-slate-300 disabled:opacity-50"
            >
              <Undo2 className="h-3 w-3" /> Undo
            </button>
          )}
        </div>
      </div>

      {/* Empty state */}
      {pendingEdits.length === 0 ? (
        <div className="flex flex-1 flex-col items-center justify-center p-6 text-center text-slate-400 gap-2">
          <FileDiff className="h-7 w-7 text-slate-600" />
          <div className="text-xs font-medium text-slate-300">No pending AI changes</div>
          <p className="text-[11px] max-w-[240px] leading-relaxed">
            Ask the AI coding agent in the middle panel to create, fix, or refactor code. Proposed edits appear here for diff review before anything is applied.
          </p>
          <p className="text-[10px] text-slate-500 mt-1">
            AI draft staging is separate from Git. Commits never run automatically.
          </p>
        </div>
      ) : (
        <div className="flex flex-1 flex-col min-h-0 overflow-hidden">
          {/* Clickable changed file list */}
          <div className="max-h-48 overflow-y-auto border-b border-slate-800 divide-y divide-slate-800/70 shrink-0">
            {pendingEdits.map((ed) => {
              const st = statByPath.get(ed.path) || {};
              const meta = ACTION_META[ed.action] || ACTION_META.update;
              const isSelected = activeEdit?.path === ed.path;
              const fileName = ed.path.split('/').pop();
              const isDelete = ed.action === 'delete';
              const unsaved = Boolean(hasUnsavedDraftForPath?.(ed.path));
              return (
                <div
                  key={ed.path}
                  className={`px-3 py-1.5 transition-colors ${
                    isSelected ? 'bg-slate-800/90' : 'hover:bg-slate-900/80'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <button
                      type="button"
                      onClick={() => {
                        setShowLargeDiff(false);
                        onSelectPath?.(ed.path);
                      }}
                      className="flex flex-1 items-center gap-2 min-w-0 text-left"
                    >
                      <span
                        className={`inline-flex items-center justify-center rounded border px-1 text-[9px] font-bold shrink-0 ${meta.cls}`}
                      >
                        {meta.label}
                      </span>
                      <span className="min-w-0 truncate">
                        <span className="font-mono text-[11px] font-medium text-slate-100">
                          {fileName}
                        </span>
                        <span className="ml-1.5 font-mono text-[9px] text-slate-500 truncate">
                          {ed.path}
                        </span>
                      </span>
                    </button>
                    <div className="flex items-center gap-2 shrink-0">
                      <span className="font-mono text-[10px] text-emerald-400">
                        +{(st.additions || 0).toLocaleString()}
                      </span>
                      <span className="font-mono text-[10px] text-rose-400">
                        -{(st.deletions || 0).toLocaleString()}
                      </span>
                      <ProportionalBar additions={st.additions || 0} deletions={st.deletions || 0} />
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-2 mt-1">
                    <div className="flex items-center gap-2 text-[9px] text-slate-400">
                      <span>Pending review</span>
                      {unsaved && (
                        <span className="rounded bg-amber-950/70 px-1 text-amber-300">
                          Local unsaved edit
                        </span>
                      )}
                      {isDelete && (
                        <label className="inline-flex items-center gap-1 text-rose-300 cursor-pointer">
                          <input
                            type="checkbox"
                            checked={Boolean(approvedDeletes[ed.path])}
                            onChange={(e) => onToggleDeleteApproval?.(ed.path, e.target.checked)}
                          />
                          Confirm delete
                        </label>
                      )}
                    </div>
                    <div className="flex items-center gap-1">
                      <button
                        type="button"
                        disabled={isBusy || (isDelete && !approvedDeletes[ed.path])}
                        onClick={() => onApplyFile?.(ed.path, st.base_hash || ed.base_hash || null)}
                        className="inline-flex items-center gap-0.5 rounded bg-emerald-700/80 hover:bg-emerald-600 px-1.5 py-0.5 text-[9px] font-semibold text-white disabled:opacity-40"
                      >
                        {isDelete ? <Trash2 className="h-2.5 w-2.5" /> : <Check className="h-2.5 w-2.5" />}
                        Apply
                      </button>
                      <button
                        type="button"
                        disabled={isBusy}
                        onClick={() => onRejectFile?.(ed.path)}
                        className="inline-flex items-center gap-0.5 rounded border border-slate-700 bg-slate-800 hover:bg-slate-700 px-1.5 py-0.5 text-[9px] text-slate-200 disabled:opacity-40"
                      >
                        <X className="h-2.5 w-2.5" /> Reject
                      </button>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>

          {/* Active file diff viewer */}
          {activeEdit && (
            <div className="flex flex-1 flex-col min-h-0">
              <div className="flex items-center justify-between gap-2 px-3 py-1 bg-slate-900 border-b border-slate-800 text-[10px]">
                <span className="font-mono text-slate-200 truncate">
                  {activeEdit.old_path ? `${activeEdit.old_path} → ${activeEdit.path}` : activeEdit.path}
                </span>
                <span className="text-slate-400 shrink-0">
                  Original ↔ AI Staged Draft
                </span>
              </div>
              {activeStats.is_binary ? (
                <div className="flex flex-1 items-center justify-center p-4 text-xs text-slate-400">
                  Binary file diff preview is not rendered. Review metadata before applying.
                </div>
              ) : activeIsLarge && !showLargeDiff ? (
                <div className="flex flex-1 flex-col items-center justify-center p-6 text-center gap-2 text-xs text-amber-200 bg-amber-950/20">
                  <AlertTriangle className="h-5 w-5 text-amber-400" />
                  <div>
                    Large diff ({(activeStats.additions || 0).toLocaleString()} additions,{' '}
                    {(activeStats.deletions || 0).toLocaleString()} deletions).
                  </div>
                  <button
                    type="button"
                    onClick={() => setShowLargeDiff(true)}
                    className="rounded-md bg-amber-600 hover:bg-amber-500 px-3 py-1 text-[11px] font-semibold text-white"
                  >
                    Load Diff Preview
                  </button>
                </div>
              ) : (
                <div className="flex-1 min-h-0">
                  <MonacoCodeEditor
                    mode="diff"
                    language={activeEdit.language || 'plaintext'}
                    original={activeEdit.original_content || ''}
                    modified={activeEdit.updated_content || ''}
                    readOnly
                  />
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* Honest footer separating AI review from Git commit */}
      <div className="flex items-center justify-between px-3 py-1.5 border-t border-slate-800 bg-slate-900/70 text-[10px] text-slate-500 shrink-0">
        <span>All AI changes require explicit approval.</span>
        <span className="inline-flex items-center gap-1 text-slate-400">
          <RotateCcw className="h-2.5 w-2.5" /> No auto-commit
        </span>
      </div>
    </div>
  );
}
