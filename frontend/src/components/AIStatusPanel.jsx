export const EMPTY_MODEL_STATUS = Object.freeze({
  conversation_id: null,
  provider: null,
  model_id: null,
  input_tokens: 0,
  output_tokens: 0,
  used_tokens: 0,
  total_tokens: 0,
  total_tokens_calculated: false,
  current_context_usage: 0,
  context_limit: null,
  remaining_context_tokens: null,
  context_usage_percent: null,
  latency_ms: null,
  status: 'idle',
  usage_source: 'empty',
  failover_history: [],
  daily_tokens_used: null,
  daily_tokens_limit: null,
});

function fmtNum(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) {
    return 'Not available';
  }
  return Number(val).toLocaleString();
}

export default function AIStatusPanel({ status, isLoading }) {
  const effective = status || EMPTY_MODEL_STATUS;
  const st = isLoading ? 'loading' : effective.status || 'idle';

  const dotCls =
    st === 'active'
      ? 'bg-emerald-400 shadow-[0_0_6px_rgba(52,211,153,0.7)]'
      : st === 'loading'
      ? 'bg-amber-400 animate-pulse'
      : st === 'failed'
      ? 'bg-rose-400'
      : 'bg-slate-500';

  const modelLabel = isLoading
    ? 'Loading...'
    : effective.model_id || 'Not available';

  const totalTokensVal = effective.total_tokens;
  const remainingVal =
    effective.remaining_context_tokens !== null &&
    effective.remaining_context_tokens !== undefined
      ? effective.remaining_context_tokens
      : effective.model_id && effective.context_limit !== null && effective.context_limit !== undefined
      ? effective.context_limit
      : null;

  const hasDailyQuota =
    effective.daily_tokens_used !== null &&
    effective.daily_tokens_used !== undefined &&
    effective.daily_tokens_limit !== null &&
    effective.daily_tokens_limit !== undefined;

  return (
    <div
      data-testid="ai-status-panel"
      className="mt-2.5 flex flex-wrap items-center justify-between gap-x-5 gap-y-1.5 rounded-xl border border-slate-800 bg-[#111827] px-3.5 py-2 text-[11px] text-slate-300 shadow-sm"
    >
      <div className="flex min-w-0 items-center gap-2">
        <span className={`h-2 w-2 shrink-0 rounded-full ${dotCls}`} />
        <span className="text-slate-500">Model:</span>
        <span className="truncate font-mono font-medium text-slate-100" title={modelLabel}>
          {modelLabel}
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 font-mono">
        <div>
          <span className="font-sans text-slate-500 mr-1.5">Total Tokens:</span>
          <span className="text-slate-100">
            {isLoading && effective.usage_source === 'empty' ? '...' : fmtNum(totalTokensVal)}
          </span>
        </div>
        <div>
          <span className="font-sans text-slate-500 mr-1.5">Remaining Tokens:</span>
          <span className="text-emerald-400">
            {isLoading && effective.usage_source === 'empty' ? '...' : fmtNum(remainingVal)}
          </span>
        </div>
        {hasDailyQuota && (
          <div>
            <span className="font-sans text-slate-500 mr-1.5">Today:</span>
            <span className="text-sky-300">
              {Number(effective.daily_tokens_used).toLocaleString()} / {Number(effective.daily_tokens_limit).toLocaleString()}
            </span>
          </div>
        )}
      </div>
    </div>
  );
}
