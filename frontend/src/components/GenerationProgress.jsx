import { FileText, Loader2 } from 'lucide-react';

export default function GenerationProgress({ label = 'Generating document...', detail = '' }) {
  return (
    <div
      role="status"
      aria-live="polite"
      data-testid="generation-progress"
      className="flex items-center gap-3 rounded-2xl border border-blue-200/70 dark:border-violet-700/50 bg-sky-50/70 dark:bg-slate-900/90 px-4 py-3 max-w-md shadow-sm"
    >
      <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-white dark:bg-slate-800 border border-blue-200/80 dark:border-violet-600/40 text-blue-600 dark:text-violet-300">
        <Loader2 className="h-4 w-4 animate-spin" />
      </div>
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
          <FileText className="h-3.5 w-3.5 text-blue-600 dark:text-violet-400 shrink-0" />
          <span className="truncate">{label}</span>
        </div>
        {detail && (
          <p className="text-[11px] text-slate-500 dark:text-slate-400 truncate">{detail}</p>
        )}
        <div className="h-1 w-full overflow-hidden rounded-full bg-blue-100 dark:bg-slate-800">
          <div className="h-full w-2/3 animate-pulse rounded-full ascen-gradient" />
        </div>
      </div>
    </div>
  );
}
