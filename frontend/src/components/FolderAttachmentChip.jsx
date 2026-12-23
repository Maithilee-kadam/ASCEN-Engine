import { AlertCircle, CheckCircle2, Folder, Loader2, X } from 'lucide-react';

export const EMPTY_WS_UPLOAD = {
  status: 'idle', // idle | uploading | ready | error
  name: '',
  fileCount: 0,
  error: '',
};

export default function FolderAttachmentChip({
  workspace,
  uploadState,
  onRemove,
  actions = null,
}) {
  const hasBar = uploadState?.status !== 'idle' || Boolean(workspace);
  if (!hasBar) return null;

  const isUploading = uploadState?.status === 'uploading';
  const isError = uploadState?.status === 'error';
  const displayName = workspace?.name || uploadState?.name || 'Project Folder';
  const displayCount = isUploading
    ? uploadState?.fileCount || 0
    : workspace?.files?.length ?? uploadState?.fileCount ?? 0;

  return (
    <div
      data-testid="workspace-status-bar"
      className={`flex items-start sm:items-center justify-between gap-2 rounded-2xl border px-3 py-2 text-xs ${
        isError
          ? 'border-rose-200 dark:border-rose-800/60 bg-rose-50/70 dark:bg-rose-950/30 text-rose-700 dark:text-rose-300'
          : 'border-sky-200/80 dark:border-slate-700 bg-sky-50/50 dark:bg-slate-800/70 text-slate-700 dark:text-slate-200'
      }`}
    >
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 min-w-0 flex-1">
        {isUploading ? (
          <Loader2 className="h-4 w-4 shrink-0 animate-spin text-violet-600 dark:text-violet-400" />
        ) : isError ? (
          <AlertCircle className="h-4 w-4 shrink-0 text-rose-600 dark:text-rose-400" />
        ) : (
          <Folder className="h-4 w-4 shrink-0 text-violet-600 dark:text-violet-400" />
        )}
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="truncate max-w-[180px] sm:max-w-[260px] font-semibold">
              {displayName}
            </span>
            {isUploading && (
              <span className="text-[11px] font-medium text-violet-700 dark:text-violet-300">
                Uploading...
              </span>
            )}
            {uploadState?.status === 'ready' && (
              <span className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-700 dark:text-emerald-300">
                <CheckCircle2 className="h-3 w-3" />
                Attached
              </span>
            )}
          </div>
          <div className="text-[11px] text-slate-500 dark:text-slate-400">
            {displayCount} {displayCount === 1 ? 'file' : 'files'}
            {isError && uploadState?.error ? ` · Failed: ${uploadState.error}` : ''}
          </div>
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-end gap-1.5 shrink-0">
        {actions}
        {!isUploading && onRemove && (
          <button
            type="button"
            onClick={onRemove}
            className="inline-flex items-center justify-center rounded-lg p-1 text-slate-400 hover:text-slate-700 hover:bg-white/80 dark:hover:text-white dark:hover:bg-slate-700 transition-colors"
            aria-label="Remove project folder"
            title="Remove folder from prompt"
            data-testid="remove-attached-folder"
          >
            <X className="h-4 w-4" />
          </button>
        )}
      </div>
    </div>
  );
}
