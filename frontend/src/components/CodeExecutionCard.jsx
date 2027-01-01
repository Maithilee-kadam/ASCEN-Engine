import { useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  CornerDownLeft,
  FileCode2,
  Loader2,
  Play,
  RotateCcw,
  Server,
  ShieldCheck,
  Square,
  TerminalSquare,
  XCircle,
} from 'lucide-react';

const STATUS_META = {
  passed: {
    label: 'Passed',
    cls: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/50 dark:text-emerald-300 dark:border-emerald-800/60',
    icon: CheckCircle2,
  },
  failed: {
    label: 'Failed',
    cls: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800/60',
    icon: XCircle,
  },
  compile_error: {
    label: 'Compile Error',
    cls: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800/60',
    icon: XCircle,
  },
  timeout: {
    label: 'Timed Out',
    cls: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800/60',
    icon: Clock,
  },
  awaiting_input: {
    label: 'Input Required',
    cls: 'bg-sky-50 text-sky-700 border-sky-200 dark:bg-sky-950/50 dark:text-sky-300 dark:border-sky-800/60',
    icon: TerminalSquare,
  },
  service_detected: {
    label: 'Service Detected',
    cls: 'bg-sky-50 text-sky-700 border-sky-200 dark:bg-sky-950/50 dark:text-sky-300 dark:border-sky-800/60',
    icon: Server,
  },
  blocked: {
    label: 'Blocked',
    cls: 'bg-amber-50 text-amber-800 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800/60',
    icon: AlertTriangle,
  },
  sandbox_unavailable: {
    label: 'Docker Unavailable',
    cls: 'bg-amber-50 text-amber-800 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800/60',
    icon: AlertTriangle,
  },
  cancelled: {
    label: 'Cancelled',
    cls: 'bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
    icon: XCircle,
  },
  running: {
    label: 'Running',
    cls: 'bg-violet-50 text-violet-700 border-violet-200 dark:bg-violet-950/50 dark:text-violet-300 dark:border-violet-800/60',
    icon: Loader2,
  },
  error: {
    label: 'Error',
    cls: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800/60',
    icon: XCircle,
  },
};

const TONE_CLS = {
  success: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/50 dark:text-emerald-300 dark:border-emerald-800/60',
  warning: 'bg-amber-50 text-amber-800 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800/60',
  error: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800/60',
  info: 'bg-sky-50 text-sky-700 border-sky-200 dark:bg-sky-950/50 dark:text-sky-300 dark:border-sky-800/60',
};

function compileBadgeCls(status) {
  if (status === 'passed') {
    return 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-800/60';
  }
  if (status === 'failed' || status === 'timeout') {
    return 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/40 dark:text-rose-300 dark:border-rose-800/60';
  }
  return 'bg-slate-50 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700';
}

export default function CodeExecutionCard({
  artifact,
  messageId,
  conversationId,
  onRerun,
  onSubmitStdin,
  onCancelExecution,
  isRunning = false,
  embedded = false,
}) {
  const [liveInput, setLiveInput] = useState('');
  const [retryArgInput, setRetryArgInput] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [sendingInput, setSendingInput] = useState(false);
  const [inputError, setInputError] = useState('');
  const [cancelling, setCancelling] = useState(false);
  const liveInputRef = useRef(null);
  const sendingInputRef = useRef(false);

  const pendingInput = artifact?.pending_input_request || null;
  const isActiveLive =
    artifact?.status === 'running' || artifact?.status === 'awaiting_input';
  const showRuntimeInput =
    Boolean(pendingInput) &&
    isActiveLive &&
    typeof onSubmitStdin === 'function';

  useEffect(() => {
    if (showRuntimeInput) {
      setLiveInput('');
      setInputError('');
      requestAnimationFrame(() => liveInputRef.current?.focus());
    }
  }, [showRuntimeInput, pendingInput?.input_seq, artifact?.execution_id]);

  if (!artifact) return null;

  const baseMeta = STATUS_META[artifact.status] || STATUS_META.error;
  const effectiveLabel = artifact.badge_label || baseMeta.label;
  const effectiveCls =
    artifact.tone && TONE_CLS[artifact.tone] ? TONE_CLS[artifact.tone] : baseMeta.cls;
  const StatusIcon = baseMeta.icon;
  const busy = isRunning || submitting || isActiveLive;
  const canRerun =
    typeof onRerun === 'function' &&
    Array.isArray(artifact.files) &&
    artifact.files.length > 0 &&
    artifact.language &&
    artifact.language !== 'unknown';
  const canCancel =
    isActiveLive &&
    Boolean(artifact.execution_id) &&
    typeof onCancelExecution === 'function';

  const handleRun = async () => {
    if (!canRerun || busy) return;
    setSubmitting(true);
    try {
      await onRerun({
        artifact,
        messageId: messageId || artifact.message_id,
        conversationId: conversationId || artifact.conversation_id,
      });
    } finally {
      setSubmitting(false);
    }
  };

  const handleSubmitRuntimeInput = async () => {
    if (!showRuntimeInput || sendingInputRef.current || !artifact.execution_id) return;
    sendingInputRef.current = true;
    setSendingInput(true);
    setInputError('');
    try {
      await onSubmitStdin({
        executionId: artifact.execution_id,
        input: liveInput, // empty string allowed
        messageId: messageId || artifact.message_id,
      });
      setLiveInput('');
    } catch (err) {
      setInputError(err?.message || 'Could not submit input to running program.');
    } finally {
      sendingInputRef.current = false;
      setSendingInput(false);
    }
  };

  const handleCancel = async () => {
    if (!canCancel || cancelling) return;
    setCancelling(true);
    try {
      await onCancelExecution({
        executionId: artifact.execution_id,
        messageId: messageId || artifact.message_id,
      });
    } finally {
      setCancelling(false);
    }
  };

  const stderrText = String(artifact.stderr || '');
  const stdoutText = String(artifact.stdout || '');
  const needsCliArgsRecovery =
    artifact.status === 'failed' &&
    Boolean(onRerun) &&
    Array.isArray(artifact.files) &&
    artifact.files.length > 0 &&
    (/\busage\s*:/i.test(stderrText + '\n' + stdoutText) ||
      /missing\s+(?:required\s+)?(?:command[- ]line\s+)?arg|argument\s+is\s+required/i.test(stderrText) ||
      artifact.outcome_kind === 'input_failure');
  const codeUsesCliArgs = Array.isArray(artifact.files) && artifact.files.some((f) =>
    /\b(?:process\.argv|sys\.argv|argparse|os\.Args|std::env::args|ARGV|\$argv|args\[|args\.length)\b/.test(String(f?.content || ''))
  );

  const handleRetryWithInput = async () => {
    if (!needsCliArgsRecovery || busy) return;
    const raw = retryArgInput.trim();
    if (!raw) return;
    setSubmitting(true);
    try {
      const tokens = raw.match(/(?:[^\s"']+|"[^"]*"|'[^']*')+/g)?.map((t) => t.replace(/^["']|["']$/g, '')) || [raw];
      await onRerun({
        artifact,
        messageId: messageId || artifact.message_id,
        conversationId: conversationId || artifact.conversation_id,
        cliArgs: codeUsesCliArgs ? tokens : undefined,
        stdinData: codeUsesCliArgs ? undefined : raw,
      });
      setRetryArgInput('');
    } finally {
      setSubmitting(false);
    }
  };

  const hasCompileInfo =
    artifact.compile_status && artifact.compile_status !== 'not_applicable';
  const hasOutputFiles =
    Array.isArray(artifact.output_files) && artifact.output_files.length > 0;
  const hasWarnings =
    Array.isArray(artifact.warnings) && artifact.warnings.length > 0;
  const hasStdout = Boolean(artifact.stdout);
  const hasStderr = Boolean(artifact.stderr);
  const hasCompileErr = Boolean(artifact.compile_stderr);
  const hasCompileOut = Boolean(artifact.compile_stdout);
  const showNoOutputInfo =
    artifact.status === 'passed' && !hasStdout && !hasStderr && !hasOutputFiles;
  const inputId = `exec-stdin-${artifact.execution_id}`;

  return (
    <div
      data-testid="code-execution-card"
      className={
        embedded
          ? 'border-t border-slate-800 bg-slate-900/95 text-slate-100 text-xs'
          : 'overflow-hidden rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-card max-w-2xl text-xs'
      }
    >
      {/* Status Header */}
      <div
        className={`flex flex-wrap items-center justify-between gap-2 px-3.5 py-2 border-b ${
          embedded
            ? 'border-slate-800 bg-slate-900'
            : 'border-slate-200/80 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-950/60'
        }`}
      >
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          {!embedded && (
            <span
              data-testid="exec-language"
              className="inline-flex items-center gap-1.5 rounded-lg bg-slate-900 dark:bg-slate-800 px-2 py-0.5 font-mono text-[11px] font-semibold text-sky-300"
            >
              <TerminalSquare className="h-3 w-3" />
              {artifact.language_label || artifact.language || 'Code'}
            </span>
          )}

          {artifact.runtime_version && (
            <span
              data-testid="exec-version"
              className={`rounded-md border px-1.5 py-0.5 font-mono text-[10px] ${
                embedded
                  ? 'border-slate-700 bg-slate-800 text-slate-300'
                  : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-600 dark:text-slate-300'
              }`}
            >
              {artifact.runtime_version}
            </span>
          )}

          {hasCompileInfo && (
            <span
              data-testid="exec-compile-status"
              className={`rounded-md border px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${compileBadgeCls(
                artifact.compile_status
              )}`}
            >
              Compile: {artifact.compile_status}
            </span>
          )}

          <span
            data-testid="exec-status"
            className={`inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${effectiveCls}`}
          >
            <StatusIcon
              className={`h-3 w-3 ${
                artifact.status === 'running' || busy ? 'animate-spin' : ''
              }`}
            />
            {effectiveLabel}
          </span>
        </div>

        <div className="flex items-center gap-2 shrink-0 text-[10px] font-mono">
          {artifact.exit_code !== null && artifact.exit_code !== undefined && (
            <span
              data-testid="exec-exit-code"
              className={embedded ? 'text-slate-400' : 'text-slate-500 dark:text-slate-400'}
            >
              exit{' '}
              <strong
                className={
                  artifact.exit_code === 0
                    ? 'text-emerald-500'
                    : 'text-rose-500'
                }
              >
                {artifact.exit_code}
              </strong>
            </span>
          )}
          {artifact.duration_ms > 0 && (
            <span
              data-testid="exec-duration"
              className={embedded ? 'text-slate-400' : 'text-slate-500 dark:text-slate-400'}
            >
              {artifact.duration_ms} ms
            </span>
          )}
          {artifact.isolated && (
            <span
              title="Executed in isolated Docker container with --network none"
              className="inline-flex items-center gap-1 rounded-md bg-emerald-500/15 px-1.5 py-0.5 font-sans font-medium text-emerald-600 dark:text-emerald-300"
            >
              <ShieldCheck className="h-3 w-3" />
              Isolated
            </span>
          )}
        </div>
      </div>

      {/* Body */}
      <div className="p-3.5 space-y-2.5">
        {/* Action bar (Stop while running; Run Again for standalone finished cards — NO unconditional input box) */}
        {(canCancel || (!embedded && canRerun && !isActiveLive)) && (
          <div className="flex items-center justify-end gap-2">
            {canCancel && (
              <button
                type="button"
                disabled={cancelling}
                onClick={handleCancel}
                data-testid="exec-cancel-btn"
                className="inline-flex shrink-0 items-center justify-center gap-1.5 rounded-xl bg-rose-600 hover:bg-rose-500 px-3 py-1.5 text-xs font-semibold text-white transition-colors disabled:opacity-50"
              >
                <Square className="h-3 w-3 fill-current" />
                <span>{cancelling ? 'Stopping...' : 'Stop'}</span>
              </button>
            )}
            {!embedded && canRerun && !isActiveLive && (
              <button
                type="button"
                disabled={busy}
                onClick={handleRun}
                data-testid="exec-rerun-btn"
                className="inline-flex shrink-0 items-center justify-center gap-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-500 px-3 py-1.5 text-xs font-semibold text-white transition-colors disabled:opacity-50"
              >
                {busy ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : artifact.status === 'awaiting_input' ? (
                  <Play className="h-3.5 w-3.5 fill-current" />
                ) : (
                  <RotateCcw className="h-3.5 w-3.5" />
                )}
                <span>{busy ? 'Running...' : 'Run Again'}</span>
              </button>
            )}
          </div>
        )}

        {/* Runtime Interactive Stdin Box — shown ONLY when backend confirms program called input() */}
        {showRuntimeInput && (
          <div
            data-testid="runtime-stdin-box"
            className="rounded-xl border border-sky-500/50 bg-sky-950/30 p-2.5 space-y-2"
          >
            <label
              htmlFor={inputId}
              data-testid="runtime-stdin-prompt"
              className="block font-mono text-[11px] font-medium text-sky-300"
            >
              {pendingInput.prompt || 'Program is waiting for input:'}
            </label>
            <div className="flex items-center gap-2">
              <input
                ref={liveInputRef}
                id={inputId}
                name={inputId}
                type="text"
                value={liveInput}
                disabled={sendingInput}
                data-testid="exec-stdin-input"
                onChange={(e) => setLiveInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    handleSubmitRuntimeInput();
                  }
                }}
                placeholder="Type input and press Enter..."
                className="flex-1 rounded-xl border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none focus:ring-2 focus:ring-sky-500/60 disabled:opacity-60"
              />
              <button
                type="button"
                disabled={sendingInput}
                onClick={handleSubmitRuntimeInput}
                data-testid="exec-stdin-submit-btn"
                className="inline-flex shrink-0 items-center justify-center gap-1 rounded-xl bg-sky-600 hover:bg-sky-500 px-3 py-1.5 text-xs font-semibold text-white transition-colors disabled:opacity-50"
              >
                {sendingInput ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <CornerDownLeft className="h-3.5 w-3.5" />
                )}
                <span>Submit</span>
              </button>
            </div>
            {inputError && (
              <div role="alert" className="text-[11px] text-rose-400">
                {inputError}
              </div>
            )}
          </div>
        )}

        {/* Inline CLI Args / Input recovery box when a program exits with Usage: or missing input */}
        {needsCliArgsRecovery && !isActiveLive && (
          <div
            data-testid="exec-retry-input-box"
            className="rounded-xl border border-amber-500/40 bg-amber-950/20 p-2.5 space-y-2"
          >
            <label
              htmlFor={`exec-retry-${artifact.execution_id}`}
              className="block font-mono text-[11px] font-medium text-amber-300"
            >
              {codeUsesCliArgs
                ? 'This program requires command-line argument(s) — enter them below and click Run:'
                : 'This program appears to need input — enter it below and click Run:'}
            </label>
            <div className="flex items-center gap-2">
              <input
                id={`exec-retry-${artifact.execution_id}`}
                type="text"
                value={retryArgInput}
                disabled={busy}
                onChange={(e) => setRetryArgInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    handleRetryWithInput();
                  }
                }}
                placeholder={codeUsesCliArgs ? 'e.g. 17' : 'Enter input...'}
                className="flex-1 rounded-xl border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none focus:ring-2 focus:ring-amber-500/60"
              />
              <button
                type="button"
                disabled={busy || !retryArgInput.trim()}
                onClick={handleRetryWithInput}
                data-testid="exec-retry-run-btn"
                className="inline-flex shrink-0 items-center justify-center gap-1 rounded-xl bg-emerald-600 hover:bg-emerald-500 px-3 py-1.5 text-xs font-semibold text-white transition-colors disabled:opacity-50"
              >
                <Play className="h-3 w-3 fill-current" />
                <span>Run</span>
              </button>
            </div>
          </div>
        )}

        {/* Warnings / Errors / Limitation note */}
        {(artifact.limitation || artifact.error_message) &&
          artifact.status !== 'passed' &&
          artifact.status !== 'awaiting_input' && (
            <div
              data-testid="exec-error-note"
              className={`rounded-xl border px-3 py-2 text-[11px] leading-relaxed ${
                artifact.status === 'blocked' ||
                artifact.status === 'sandbox_unavailable' ||
                artifact.status === 'service_detected'
                  ? 'border-sky-200 dark:border-sky-800/60 bg-sky-50/70 dark:bg-sky-950/30 text-sky-900 dark:text-sky-200'
                  : 'border-rose-200 dark:border-rose-800/60 bg-rose-50/70 dark:bg-rose-950/30 text-rose-800 dark:text-rose-200'
              }`}
            >
              {artifact.error_message && <div>{artifact.error_message}</div>}
              {artifact.limitation && (
                <div className="opacity-90 mt-0.5">{artifact.limitation}</div>
              )}
            </div>
          )}

        {hasWarnings && (
          <div
            data-testid="exec-interpretation-notes"
            className="rounded-xl border border-amber-200/80 dark:border-amber-800/60 bg-amber-50/50 dark:bg-amber-950/20 px-3 py-2 space-y-1 text-[11px] text-amber-900 dark:text-amber-200"
          >
            {artifact.warnings.map((w, i) => (
              <div key={i} className="flex items-start gap-1.5">
                <AlertTriangle className="h-3 w-3 shrink-0 mt-0.5 text-amber-500" />
                <span>{w}</span>
              </div>
            ))}
          </div>
        )}

        {/* Compiler Output */}
        {(hasCompileOut || hasCompileErr) && (
          <div className="space-y-1">
            <div className="text-[10px] font-semibold uppercase tracking-wide text-rose-400">
              Compiler Error
            </div>
            <pre
              data-testid="exec-compile-stderr"
              className="max-h-56 overflow-auto rounded-xl bg-slate-950 border border-rose-900/60 p-3 font-mono text-[11px] leading-relaxed text-rose-300 whitespace-pre-wrap"
            >
              {hasCompileErr ? artifact.compile_stderr : artifact.compile_stdout}
            </pre>
          </div>
        )}

        {/* Output Files */}
        {hasOutputFiles && (
          <div data-testid="exec-output-files" className="space-y-1.5">
            <div className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
              Generated Files ({artifact.output_files.length})
            </div>
            <div className="space-y-1.5">
              {artifact.output_files.map((f) => (
                <div
                  key={f.name}
                  className="overflow-hidden rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-950"
                >
                  <div className="flex items-center justify-between gap-2 px-3 py-1.5 border-b border-slate-800 text-[11px] text-slate-200">
                    <span className="inline-flex items-center gap-1.5 font-mono font-medium">
                      <FileCode2 className="h-3.5 w-3.5 text-sky-400" />
                      {f.name}
                    </span>
                    <span className="text-[10px] text-slate-400">
                      {f.size_bytes} bytes{f.preview_truncated ? ' · truncated' : ''}
                    </span>
                  </div>
                  {f.is_text && f.preview && (
                    <pre className="max-h-40 overflow-auto p-2.5 font-mono text-[11px] text-emerald-300 whitespace-pre-wrap">
                      {f.preview}
                    </pre>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Standard Output */}
        {(hasStdout || showNoOutputInfo) && (
          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <span className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
                Output
              </span>
              {artifact.stdout_truncated && (
                <span className="text-[10px] font-medium text-amber-500">
                  Truncated
                </span>
              )}
            </div>
            <pre
              data-testid="exec-stdout"
              className="max-h-72 overflow-auto rounded-xl bg-slate-950 p-3 font-mono text-[11px] leading-relaxed text-emerald-300 whitespace-pre-wrap"
            >
              {hasStdout
                ? artifact.stdout
                : artifact.outcome_kind === 'warning_missing_output'
                ? '(no output produced)'
                : '(completed with no output)'}
            </pre>
          </div>
        )}

        {/* Standard Error */}
        {hasStderr && (
          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <span className="text-[10px] font-semibold uppercase tracking-wide text-rose-400">
                Error
              </span>
              {artifact.stderr_truncated && (
                <span className="text-[10px] font-medium text-amber-500">
                  Truncated
                </span>
              )}
            </div>
            <pre
              data-testid="exec-stderr"
              className="max-h-56 overflow-auto rounded-xl bg-slate-950 border border-rose-900/50 p-3 font-mono text-[11px] leading-relaxed text-rose-300 whitespace-pre-wrap"
            >
              {artifact.stderr}
            </pre>
          </div>
        )}
      </div>
    </div>
  );
}
