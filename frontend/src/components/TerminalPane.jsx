import { useCallback, useEffect, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Loader2,
  Play,
  ShieldCheck,
  Sparkles,
  Square,
  Terminal,
  Trash2,
} from 'lucide-react';
import { api } from '../services/api';

const STATUS_CLS = {
  passed: 'bg-emerald-950/70 text-emerald-300 border-emerald-800/60',
  failed: 'bg-rose-950/70 text-rose-300 border-rose-800/60',
  timeout: 'bg-amber-950/70 text-amber-300 border-amber-800/60',
  cancelled: 'bg-slate-800 text-slate-300 border-slate-700',
  running: 'bg-violet-950/70 text-violet-300 border-violet-800/60',
  sandbox_unavailable: 'bg-amber-950/70 text-amber-300 border-amber-800/60',
  awaiting_approval: 'bg-sky-950/70 text-sky-300 border-sky-800/60',
  error: 'bg-rose-950/70 text-rose-300 border-rose-800/60',
};

export default function TerminalPane({
  workspaceId,
  liveTaskEvent,
  onExplainError,
  prefillCommand,
}) {
  const [runtimes, setRuntimes] = useState([
    { id: 'python', label: 'Python 3.12' },
    { id: 'node', label: 'Node.js 20' },
  ]);
  const [dockerInfo, setDockerInfo] = useState(null);
  const [runtime, setRuntime] = useState('python');
  const [command, setCommand] = useState('pytest -q');
  const [pendingApproval, setPendingApproval] = useState(null);
  const [runningExec, setRunningExec] = useState(null);
  const [history, setHistory] = useState([]);
  const [selected, setSelected] = useState(null);
  const [error, setError] = useState('');

  const loadMeta = useCallback(async () => {
    if (!workspaceId) return;
    try {
      const [rtData, histData] = await Promise.all([
        api.getTerminalRuntimes(workspaceId),
        api.getTerminalHistory(workspaceId, 20),
      ]);
      if (rtData?.runtimes?.length) setRuntimes(rtData.runtimes);
      setDockerInfo(rtData?.docker || null);
      const list = Array.isArray(histData?.executions) ? histData.executions : [];
      setHistory(list);
      if (list.length > 0 && !selected) setSelected(list[0]);
    } catch {
      // keep fallback state silently
    }
  }, [workspaceId, selected]);

  useEffect(() => {
    if (!prefillCommand?.command) return;
    setCommand(prefillCommand.command);
    if (prefillCommand.runtime) {
      const match = runtimes.find((r) => r.id === prefillCommand.runtime);
      if (match) setRuntime(match.id);
    }
    // Never auto-run — user must still go through the two-step approval bar
  }, [prefillCommand, runtimes]);

  useEffect(() => {
    loadMeta();
  }, [workspaceId]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!liveTaskEvent || !workspaceId) return;
    const { event, data } = liveTaskEvent;
    if (!data || data.workspace_id !== workspaceId) return;
    if (event === 'terminal_started') {
      setRunningExec(data.execution_id || null);
    } else if (event === 'terminal_completed' || event === 'terminal_cancelled') {
      setRunningExec(null);
      setSelected(data);
      setHistory((prev) => [data, ...prev.filter((h) => h.id !== data.id)].slice(0, 20));
    }
  }, [liveTaskEvent, workspaceId]);

  const handleRequestRun = async (e) => {
    e?.preventDefault();
    const clean = command.trim();
    if (!clean || !workspaceId) return;
    setError('');
    try {
      // Step 1: persist awaiting_approval record server-side and receive verified command_hash
      const pending = await api.runTerminalCommand(workspaceId, {
        command: clean,
        runtime,
        allow_network: false,
        approved: false,
      });
      setPendingApproval({
        id: pending.id,
        command: pending.command,
        runtime: pending.runtime,
        command_hash: pending.command_hash,
      });
      setHistory((prev) => [pending, ...prev.filter((h) => h.id !== pending.id)].slice(0, 20));
    } catch (err) {
      setError(err?.message || 'Could not create terminal approval request.');
    }
  };

  const handleApproveAndRun = async () => {
    if (!pendingApproval || !workspaceId) return;
    const { id, command: cmd, runtime: rt, command_hash } = pendingApproval;
    setPendingApproval(null);
    setError('');
    setRunningExec(id);
    try {
      // Step 2: execute ONLY with server-verified pending execution ID and matching command_hash
      const res = await api.runTerminalCommand(workspaceId, {
        command: cmd,
        runtime: rt,
        approved: true,
        approval_execution_id: id,
        command_hash,
        allow_network: false,
      });
      setSelected(res);
      setHistory((prev) => [res, ...prev.filter((h) => h.id !== res.id)].slice(0, 20));
    } catch (err) {
      setError(err?.message || 'Command execution failed.');
    } finally {
      setRunningExec(null);
    }
  };

  const handleCancelPending = async () => {
    if (!pendingApproval) return;
    const id = pendingApproval.id;
    setPendingApproval(null);
    try {
      const res = await api.cancelTerminalCommand(workspaceId, id);
      setHistory((prev) => [res, ...prev.filter((h) => h.id !== res.id)].slice(0, 20));
    } catch {
      // ignore if already expired/cancelled
    }
  };

  const handleStop = async () => {
    if (!workspaceId || !runningExec || runningExec === 'pending') return;
    try {
      await api.cancelTerminalCommand(workspaceId, runningExec);
    } catch (err) {
      setError(err?.message || 'Could not cancel execution.');
    }
  };

  const hasErrorOutput =
    selected &&
    (selected.status === 'failed' || selected.status === 'error' || Boolean(selected.stderr));

  return (
    <div className="flex flex-col h-56 border-t border-slate-200 dark:border-slate-800 bg-slate-950 text-slate-100 shrink-0">
      {/* Terminal header */}
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 bg-slate-900 border-b border-slate-800 text-[11px]">
        <div className="flex items-center gap-2">
          <Terminal className="h-3.5 w-3.5 text-sky-400" />
          <span className="font-semibold text-slate-200">Secure Sandbox Terminal</span>
          {dockerInfo && (
            <span
              className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium border ${
                dockerInfo.available
                  ? 'border-emerald-800/60 bg-emerald-950/60 text-emerald-300'
                  : 'border-amber-800/60 bg-amber-950/60 text-amber-300'
              }`}
            >
              {dockerInfo.available ? (
                <CheckCircle2 className="h-2.5 w-2.5" />
              ) : (
                <AlertTriangle className="h-2.5 w-2.5" />
              )}
              {dockerInfo.available ? 'Docker isolated' : 'Docker unavailable — static-only'}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          {selected && (
            <span
              className={`rounded border px-1.5 py-0.5 text-[10px] font-mono font-semibold ${
                STATUS_CLS[selected.status] || STATUS_CLS.error
              }`}
            >
              {selected.status}
              {selected.exit_code !== null && selected.exit_code !== undefined
                ? ` (exit ${selected.exit_code})`
                : ''}
            </span>
          )}
          {hasErrorOutput && onExplainError && (
            <button
              type="button"
              onClick={() =>
                onExplainError(
                  `Command: ${selected.command}\nExit code: ${selected.exit_code}\nSTDOUT:\n${selected.stdout || ''}\nSTDERR:\n${selected.stderr || selected.error_message || ''}`
                )
              }
              className="inline-flex items-center gap-1 rounded bg-violet-600/80 hover:bg-violet-600 px-2 py-0.5 text-[10px] font-semibold text-white"
            >
              <Sparkles className="h-2.5 w-2.5" /> Explain Error
            </button>
          )}
          <button
            type="button"
            onClick={() => setSelected(null)}
            title="Clear output"
            className="text-slate-400 hover:text-white p-0.5"
          >
            <Trash2 className="h-3 w-3" />
          </button>
        </div>
      </div>

      {/* Explicit approval bar (always shown before running ANY command) */}
      {pendingApproval && (
        <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 bg-amber-950/60 border-b border-amber-800/60 text-[11px] text-amber-200">
          <span className="flex items-center gap-1.5 min-w-0 truncate">
            <ShieldCheck className="h-3.5 w-3.5 shrink-0 text-amber-400" />
            Approve executing <code className="font-mono text-white">{pendingApproval.command}</code> in{' '}
            <strong>{pendingApproval.runtime}</strong> container (network disabled)?
          </span>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={handleApproveAndRun}
              className="rounded bg-emerald-600 hover:bg-emerald-700 px-2.5 py-0.5 text-[10px] font-semibold text-white"
            >
              Approve &amp; Run
            </button>
            <button
              type="button"
              onClick={handleCancelPending}
              className="rounded bg-slate-700 hover:bg-slate-600 px-2 py-0.5 text-[10px] text-slate-200"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* Output + history */}
      <div className="flex flex-1 min-h-0 overflow-hidden">
        <div className="flex-1 overflow-auto p-2.5 font-mono text-[11px] leading-relaxed">
          {error && <div className="text-rose-400 mb-1">{error}</div>}
          {selected ? (
            <div className="space-y-1.5">
              <div className="text-sky-400">$ [{selected.runtime}] {selected.command}</div>
              {selected.limitation && (
                <div className="text-amber-300 bg-amber-950/40 border border-amber-900/60 rounded px-2 py-1 text-[10px]">
                  {selected.limitation}
                </div>
              )}
              {selected.stdout && (
                <pre className="whitespace-pre-wrap text-slate-100">{selected.stdout}</pre>
              )}
              {selected.stderr && (
                <pre className="whitespace-pre-wrap text-rose-300">{selected.stderr}</pre>
              )}
              {!selected.stdout && !selected.stderr && selected.error_message && (
                <div className="text-amber-200">{selected.error_message}</div>
              )}
            </div>
          ) : (
            <div className="text-slate-500">
              Commands run strictly inside isolated Docker containers (never on Windows host).
              Every command requires explicit approval.
            </div>
          )}
        </div>
        {history.length > 0 && (
          <div className="hidden md:flex w-52 flex-col border-l border-slate-800 bg-slate-900/40 overflow-y-auto text-[10px]">
            <div className="px-2 py-1 text-slate-400 font-semibold border-b border-slate-800">
              History ({history.length})
            </div>
            {history.map((item) => (
              <button
                key={item.id}
                type="button"
                onClick={() => setSelected(item)}
                className={`text-left px-2 py-1.5 border-b border-slate-800/60 hover:bg-slate-800/60 ${
                  selected?.id === item.id ? 'bg-slate-800' : ''
                }`}
              >
                <div className="font-mono truncate text-slate-200">{item.command}</div>
                <div className="flex items-center justify-between text-slate-500 mt-0.5">
                  <span>{item.runtime}</span>
                  <span>{item.status}</span>
                </div>
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Command input bar */}
      <form
        onSubmit={handleRequestRun}
        className="flex items-center gap-2 px-3 py-1.5 bg-slate-900 border-t border-slate-800"
      >
        <select
          value={runtime}
          onChange={(e) => setRuntime(e.target.value)}
          className="rounded bg-slate-800 border border-slate-700 px-2 py-1 text-[11px] text-slate-200 focus:outline-none"
        >
          {runtimes.map((rt) => (
            <option key={rt.id} value={rt.id}>
              {rt.label}
            </option>
          ))}
        </select>
        <input
          type="text"
          value={command}
          onChange={(e) => setCommand(e.target.value)}
          placeholder="Enter command (e.g. pytest -q, node index.js)..."
          className="flex-1 rounded bg-slate-950 border border-slate-700 px-2.5 py-1 font-mono text-[11px] text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
        />
        {runningExec ? (
          <button
            type="button"
            onClick={handleStop}
            className="inline-flex items-center gap-1 rounded bg-rose-600 hover:bg-rose-700 px-2.5 py-1 text-[11px] font-semibold text-white"
          >
            {runningExec === 'pending' ? (
              <Loader2 className="h-3 w-3 animate-spin" />
            ) : (
              <Square className="h-3 w-3 fill-current" />
            )}
            Stop
          </button>
        ) : (
          <button
            type="submit"
            disabled={!command.trim()}
            className="inline-flex items-center gap-1 rounded bg-sky-600 hover:bg-sky-500 px-2.5 py-1 text-[11px] font-semibold text-white disabled:opacity-50"
          >
            <Play className="h-3 w-3" /> Run
          </button>
        )}
      </form>
    </div>
  );
}
