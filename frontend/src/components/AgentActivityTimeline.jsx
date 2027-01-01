import { useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  HelpCircle,
  Loader2,
  Wrench,
  Zap,
} from 'lucide-react';

export function AgentActivityTimeline({ trace, live = false }) {
  const steps = Array.isArray(trace?.steps) ? trace.steps : [];
  const toolCalls = Array.isArray(trace?.tool_calls) ? trace.tool_calls : [];
  const hadErrors = Boolean(trace?.had_errors);
  const pausedForUser = Boolean(trace?.paused_for_user);
  const [expanded, setExpanded] = useState(live);

  if (steps.length === 0 && toolCalls.length === 0) return null;

  const hasParallel = toolCalls.some((tc) => Boolean(tc.parallel));
  const totalMs = toolCalls.reduce((acc, tc) => acc + (Number(tc.duration_ms) || 0), 0);

  const headerLabel = live
    ? toolCalls.length > 0
      ? `Running steps (${toolCalls.length} tool call${toolCalls.length === 1 ? '' : 's'})...`
      : 'Planning response...'
    : pausedForUser
    ? 'Paused for your input'
    : toolCalls.length > 0
    ? `Thought & used ${toolCalls.length} tool${toolCalls.length === 1 ? '' : 's'}${totalMs > 0 ? ` · ${totalMs}ms` : ''}`
    : 'Execution steps';

  return (
    <div
      data-testid="agent-activity-timeline"
      className="rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-900/70 text-xs overflow-hidden"
    >
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        className="w-full flex items-center justify-between gap-2 px-3.5 py-2 text-left hover:bg-slate-100/80 dark:hover:bg-slate-800/60 transition-colors"
      >
        <div className="flex items-center gap-2 min-w-0">
          {live ? (
            <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-violet-500" />
          ) : pausedForUser ? (
            <HelpCircle className="h-3.5 w-3.5 shrink-0 text-amber-500" />
          ) : hadErrors ? (
            <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-500" />
          ) : (
            <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" />
          )}
          <span className="font-medium text-slate-700 dark:text-slate-200 truncate">
            {headerLabel}
          </span>
          {hasParallel && (
            <span className="inline-flex items-center gap-0.5 rounded-full bg-violet-100 dark:bg-violet-950/60 px-1.5 py-0.5 text-[10px] font-medium text-violet-700 dark:text-violet-300 shrink-0">
              <Zap className="h-2.5 w-2.5" />
              parallel
            </span>
          )}
        </div>
        {expanded ? (
          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-slate-400" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5 shrink-0 text-slate-400" />
        )}
      </button>

      {expanded && (
        <div className="border-t border-slate-200/70 dark:border-slate-800 px-3.5 py-2.5 space-y-2">
          {steps.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {steps.map((step, i) => {
                const st = step.status || 'pending';
                const cls =
                  st === 'completed'
                    ? 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-800/50'
                    : st === 'running'
                    ? 'bg-violet-50 text-violet-700 border-violet-200 dark:bg-violet-950/40 dark:text-violet-300 dark:border-violet-800/50'
                    : 'bg-white text-slate-500 border-slate-200 dark:bg-slate-950 dark:text-slate-400 dark:border-slate-800';
                return (
                  <span
                    key={step.key || i}
                    className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-medium ${cls}`}
                  >
                    {st === 'running' && <Loader2 className="h-2.5 w-2.5 animate-spin" />}
                    {st === 'completed' && <CheckCircle2 className="h-2.5 w-2.5" />}
                    {step.title}
                  </span>
                );
              })}
            </div>
          )}

          {toolCalls.length > 0 && (
            <ul className="space-y-1">
              {toolCalls.map((tc, i) => {
                const ok = tc.ok !== false;
                const running = tc.status === 'running';
                return (
                  <li
                    key={tc.call_id || `${tc.tool}-${i}`}
                    className="flex items-start justify-between gap-2 rounded-lg bg-white/80 dark:bg-slate-950/60 border border-slate-200/60 dark:border-slate-800/80 px-2.5 py-1.5"
                  >
                    <div className="flex items-center gap-1.5 min-w-0">
                      {running ? (
                        <Loader2 className="h-3 w-3 shrink-0 animate-spin text-violet-500" />
                      ) : ok ? (
                        <Wrench className="h-3 w-3 shrink-0 text-slate-400" />
                      ) : (
                        <AlertTriangle className="h-3 w-3 shrink-0 text-amber-500" />
                      )}
                      <span className="font-mono text-[10px] font-semibold text-slate-600 dark:text-slate-300 shrink-0">
                        {tc.tool}
                      </span>
                      <span className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
                        {tc.summary || (running ? 'Running...' : '')}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {tc.parallel && (
                        <span className="text-[9px] font-medium uppercase tracking-wide text-violet-500">
                          par
                        </span>
                      )}
                      {typeof tc.duration_ms === 'number' && tc.duration_ms >= 0 && (
                        <span className="font-mono text-[10px] text-slate-400">
                          {tc.duration_ms}ms
                        </span>
                      )}
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

export function ClarificationCard({ artifact, onSelectOption, disabled = false }) {
  const options = Array.isArray(artifact?.options) ? artifact.options : [];
  if (!artifact?.question || options.length === 0) return null;

  return (
    <div
      data-testid="clarification-card"
      className="rounded-2xl border border-violet-200/80 dark:border-violet-800/60 bg-violet-50/50 dark:bg-slate-900 p-3.5 space-y-2.5"
    >
      <div className="flex items-center gap-1.5 text-xs font-semibold text-violet-700 dark:text-violet-300">
        <HelpCircle className="h-3.5 w-3.5 shrink-0" />
        <span>Quick clarification</span>
      </div>
      <div className="flex flex-wrap gap-2">
        {options.map((opt, idx) => (
          <button
            key={`${opt}-${idx}`}
            type="button"
            disabled={disabled}
            onClick={() => onSelectOption?.(opt)}
            className="rounded-xl border border-violet-200 dark:border-violet-700/70 bg-white dark:bg-slate-950 px-3 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:border-violet-400 hover:bg-violet-50 dark:hover:bg-violet-950/40 transition-colors disabled:opacity-50"
          >
            {opt}
          </button>
        ))}
      </div>
    </div>
  );
}

export default AgentActivityTimeline;
