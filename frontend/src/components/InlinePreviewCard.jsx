import { useCallback, useEffect, useState } from 'react';
import { ExternalLink, FileText, Loader2, Play, RotateCw, Square, Wrench } from 'lucide-react';
import { api } from '../services/api';

/**
 * Live Preview card rendered inside AI Agent Chat messages.
 * - Syncs live service state from backend on mount so stale chat snapshots never hide failures.
 * - Shows exact failure/stop reasons and on-demand container logs.
 * - Supports Retry (requests a fresh single-use approval) and verified clickable Open Preview links.
 */
export default function InlinePreviewCard({ workspaceId, preview }) {
  const [state, setState] = useState(preview);
  const [busy, setBusy] = useState(null);
  const [actionError, setActionError] = useState('');
  const [repairNote, setRepairNote] = useState('');
  const [showLogs, setShowLogs] = useState(false);
  const [logsText, setLogsText] = useState('');
  const [logsLoading, setLogsLoading] = useState(false);

  const isRunning = state?.status === 'running';
  const isFailed = state?.status === 'failed';
  const isStopped = state?.status === 'stopped' || state?.status === 'cancelled';
  const isAwaitingApproval = state?.status === 'awaiting_approval' && Boolean(state?.command_hash);
  const isVerified = Boolean(
    state?.verified && isRunning && (state?.direct_url || state?.host_port || state?.preview_url)
  );

  const fetchLogs = useCallback(async (serviceId) => {
    if (!workspaceId || !serviceId) return;
    setLogsLoading(true);
    try {
      const res = await api.getWorkspaceServiceLogs(workspaceId, serviceId, 150);
      const text = typeof res === 'string' ? res : res?.logs || res?.output || '';
      setLogsText(text.trim() || 'No container logs available.');
    } catch (err) {
      setLogsText(err?.message || 'Could not fetch service logs.');
    } finally {
      setLogsLoading(false);
    }
  }, [workspaceId]);

  const syncLiveStatus = useCallback(async (serviceId) => {
    if (!workspaceId || !serviceId) return null;
    try {
      const list = await api.listWorkspaceServices(workspaceId);
      const items = Array.isArray(list) ? list : list?.services || [];
      const match = items.find((s) => s.id === serviceId);
      if (!match) return null;

      setState((prev) => ({
        ...prev,
        service_id: match.id,
        status: match.status || prev.status,
        health_status: match.health_status || prev.health_status,
        error_message: match.error_message ?? (match.status === 'running' ? null : prev.error_message),
        verified: match.status === 'running' ? Boolean(prev.verified && (prev.direct_url || prev.host_port || prev.preview_url)) : false,
        preview_url: match.status === 'running' ? prev.preview_url : null,
        direct_url:
          match.status === 'running' && match.host_port
            ? `http://127.0.0.1:${match.host_port}/`
            : match.status === 'running'
              ? prev.direct_url || null
              : null,
        container_port: match.container_port || prev.container_port,
        host_port: match.status === 'running' ? (match.host_port || prev.host_port || null) : null,
        command: match.command || prev.command,
        command_hash: match.command_hash || prev.command_hash,
        allow_inter_service_network:
          typeof match.allow_inter_service_network === 'boolean'
            ? match.allow_inter_service_network
            : prev.allow_inter_service_network,
        allow_outbound_network:
          typeof match.allow_outbound_network === 'boolean'
            ? match.allow_outbound_network
            : prev.allow_outbound_network,
        allow_loopback_preview:
          typeof match.allow_loopback_preview === 'boolean'
            ? match.allow_loopback_preview
            : prev.allow_loopback_preview,
      }));

      // If service is running, verify preview health so Open Preview URL appears immediately
      if (match.status === 'running') {
        try {
          const verified = await api.verifyWorkspacePreview(workspaceId, match.id);
          setState((prev) => ({
            ...prev,
            ...verified,
            host_port: verified.verified ? (verified.host_port ?? prev.host_port ?? null) : null,
            direct_url: verified.verified ? (verified.direct_url ?? prev.direct_url ?? null) : null,
            command: verified.command || prev.command,
            command_hash: verified.command_hash || prev.command_hash,
            extra_env:
              verified.extra_env && Object.keys(verified.extra_env).length > 0
                ? verified.extra_env
                : prev.extra_env,
            allow_inter_service_network:
              verified.allow_inter_service_network ?? prev.allow_inter_service_network,
            allow_outbound_network:
              verified.allow_outbound_network ?? prev.allow_outbound_network,
            allow_loopback_preview:
              verified.allow_loopback_preview ?? prev.allow_loopback_preview,
          }));
        } catch {
          // Keep running status even if preview health probe fails
        }
      }
      return match;
    } catch {
      return null;
    }
  }, [workspaceId]);

  // Sync stale chat snapshot against live DB state on mount
  useEffect(() => {
    if (!workspaceId || !preview?.service_id) return;
    syncLiveStatus(preview.service_id);
  }, [workspaceId, preview?.service_id, syncLiveStatus]);

  if (!state) return null;

  const handleApproveAndRun = async () => {
    if (!workspaceId || !state.service_id || !state.command_hash || busy) return;
    setBusy('approve');
    setActionError('');
    try {
      const started = await api.startWorkspaceService(workspaceId, {
        service_name: state.service_name,
        subdir: state.app_root || '.',
        runtime: state.runtime,
        command: state.command,
        container_port: state.container_port,
        allow_inter_service_network: Boolean(state.allow_inter_service_network),
        allow_outbound_network: Boolean(state.allow_outbound_network),
        allow_loopback_preview: Boolean(state.allow_loopback_preview),
        extra_env: state.extra_env || {},
        approved: true,
        approval_service_id: state.service_id,
        command_hash: state.command_hash,
      });
      if (started.status !== 'running') {
        setState((prev) => ({
          ...prev,
          status: started.status || 'failed',
          health_status: started.health_status || 'unhealthy',
          verified: false,
          preview_url: null,
          direct_url: null,
          host_port: null,
          error_message: started.error_message || 'Container failed to start.',
        }));
        setShowLogs(true);
        await fetchLogs(state.service_id);
        return;
      }
      const verified = await api.verifyWorkspacePreview(workspaceId, state.service_id);
      setState((prev) => ({ ...prev, ...verified }));
    } catch (err) {
      setActionError(err?.message || 'Could not start service.');
      const synced = await syncLiveStatus(state.service_id);
      if (synced && (synced.status === 'failed' || synced.status === 'stopped')) {
        setShowLogs(true);
        await fetchLogs(state.service_id);
      }
    } finally {
      setBusy(null);
    }
  };

  const handleRequestFreshApproval = async () => {
    if (!workspaceId || busy) return;
    setBusy('retry');
    setActionError('');
    setShowLogs(false);
    setLogsText('');
    try {
      const pending = await api.startWorkspaceService(workspaceId, {
        service_name: state.service_name,
        subdir: state.app_root || '.',
        runtime: state.runtime,
        command: state.command,
        container_port: state.container_port,
        allow_inter_service_network: state.allow_inter_service_network !== false,
        allow_outbound_network: state.allow_outbound_network !== false,
        allow_loopback_preview: state.allow_loopback_preview !== false,
        extra_env: state.extra_env || {},
        approved: false,
      });
      setState((prev) => ({
        ...prev,
        service_id: pending.id,
        status: pending.status || 'awaiting_approval',
        health_status: pending.health_status || 'unknown',
        command: pending.command || prev.command,
        command_hash: pending.command_hash || prev.command_hash,
        verified: false,
        preview_url: null,
        direct_url: null,
        host_port: null,
        error_message: "Fresh approval ready — click 'Approve & Run' to start this service.",
      }));
    } catch (err) {
      setActionError(err?.message || 'Could not prepare retry.');
    } finally {
      setBusy(null);
    }
  };

  const directPreviewUrl =
    isVerified && state.host_port
      ? `http://127.0.0.1:${state.host_port}/`
      : isVerified && state.direct_url
        ? state.direct_url
        : null;

  const displayPreviewUrl = directPreviewUrl || state.preview_url;

  const handleOpenPreview = async () => {
    if (!workspaceId || !state.service_id || !displayPreviewUrl || busy) return;
    setBusy('open');
    setActionError('');
    try {
      if (directPreviewUrl) {
        window.open(directPreviewUrl, '_blank', 'noopener,noreferrer');
      } else {
        await api.createPreviewSession(workspaceId, state.service_id);
        window.open(state.preview_url, '_blank', 'noopener,noreferrer');
      }
    } catch (err) {
      setActionError(err?.message || 'Could not open preview session.');
    } finally {
      setBusy(null);
    }
  };

  const handleStop = async () => {
    if (!workspaceId || !state.service_id || busy) return;
    setBusy('stop');
    setActionError('');
    try {
      const res = await api.stopWorkspaceService(workspaceId, state.service_id);
      setState((prev) => ({
        ...prev,
        status: res.status || 'stopped',
        health_status: res.health_status || 'stopped',
        verified: false,
        preview_url: null,
        direct_url: null,
        host_port: null,
        error_message: res.error_message || 'Stopped by user.',
      }));
    } catch (err) {
      setActionError(err?.message || 'Could not stop service.');
    } finally {
      setBusy(null);
    }
  };

  const handleRestart = async () => {
    if (!workspaceId || !state.service_id || busy) return;
    setBusy('restart');
    setActionError('');
    try {
      const restarted = await api.restartWorkspaceService(workspaceId, state.service_id);
      if (restarted?.status && restarted.status !== 'running') {
        setState((prev) => ({
          ...prev,
          status: restarted.status,
          health_status: restarted.health_status || 'unhealthy',
          verified: false,
          preview_url: null,
          direct_url: null,
          host_port: null,
          error_message: restarted.error_message || 'Service failed to restart.',
        }));
        setShowLogs(true);
        await fetchLogs(state.service_id);
        return;
      }
      const verified = await api.verifyWorkspacePreview(workspaceId, state.service_id);
      setState((prev) => ({ ...prev, ...verified }));
    } catch (err) {
      setActionError(err?.message || 'Could not restart service.');
      await syncLiveStatus(state.service_id);
      setShowLogs(true);
      await fetchLogs(state.service_id);
    } finally {
      setBusy(null);
    }
  };

  const handleAutoRepair = async () => {
    if (!workspaceId || !state.service_id || busy) return;
    setBusy('repair');
    setActionError('');
    setRepairNote('Diagnosing logs & applying targeted AI patch…');
    try {
      const res = await api.autoRepairWorkspaceService(workspaceId, state.service_id, 2, true);
      const files = Array.isArray(res?.applied_files) ? res.applied_files : [];
      if (res?.healed) {
        setRepairNote(
          files.length
            ? `Auto-repaired (${files.join(', ')}) and restarted cleanly.`
            : 'Service passed health & smoke check.'
        );
        const verified = await api.verifyWorkspacePreview(workspaceId, state.service_id);
        setState((prev) => ({ ...prev, ...verified, error_message: null }));
      } else {
        setRepairNote('');
        setActionError(res?.remaining_error || 'Auto-repair could not fully heal the service.');
        await syncLiveStatus(state.service_id);
        setShowLogs(true);
        await fetchLogs(state.service_id);
      }
    } catch (err) {
      setRepairNote('');
      setActionError(err?.message || 'Auto-repair failed.');
      await syncLiveStatus(state.service_id);
    } finally {
      setBusy(null);
    }
  };

  const handleToggleLogs = async () => {
    const next = !showLogs;
    setShowLogs(next);
    if (next) {
      await fetchLogs(state.service_id);
    }
  };

  const statusBadge = isRunning
    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30'
    : isFailed
      ? 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/30'
      : 'bg-slate-200/70 dark:bg-slate-800 text-slate-600 dark:text-slate-300 border-slate-300 dark:border-slate-700';

  const healthBadge =
    state.health_status === 'healthy'
      ? 'text-emerald-600 dark:text-emerald-400'
      : state.health_status === 'unhealthy' || state.health_status === 'timeout'
        ? 'text-rose-600 dark:text-rose-400'
        : 'text-slate-500 dark:text-slate-400';

  return (
    <div className="mt-2.5 rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/90 dark:bg-slate-900/80 overflow-hidden text-[11px]">
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 border-b border-slate-200/80 dark:border-slate-800">
        <div className="flex items-center gap-2 min-w-0">
          <span className="font-semibold text-slate-800 dark:text-slate-100 truncate">
            {state.service_name}
          </span>
          <span className="rounded bg-slate-200/70 dark:bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-slate-600 dark:text-slate-300">
            {state.runtime}{state.framework ? ` · ${state.framework}` : ''}
          </span>
          <span className={`rounded border px-1.5 py-0.5 text-[10px] font-medium ${statusBadge}`}>
            {state.status}
          </span>
        </div>
        <span className={`text-[10px] font-medium ${healthBadge}`}>
          Health: {state.health_status || 'unknown'}
        </span>
      </div>

      <div className="px-3 py-2 space-y-2">
        {isVerified ? (
          <div className="flex items-center justify-between gap-2 rounded-lg border border-emerald-200 dark:border-emerald-900/60 bg-emerald-50/70 dark:bg-emerald-950/30 px-2.5 py-1.5">
            <span className="truncate font-mono text-[10px] text-emerald-800 dark:text-emerald-200">
              {displayPreviewUrl}
            </span>
            <button
              type="button"
              disabled={Boolean(busy)}
              onClick={handleOpenPreview}
              className="inline-flex items-center gap-1 shrink-0 rounded-md bg-emerald-600 hover:bg-emerald-700 px-2 py-1 text-[10px] font-semibold text-white disabled:opacity-50"
            >
              {busy === 'open' ? <Loader2 className="h-3 w-3 animate-spin" /> : <ExternalLink className="h-3 w-3" />}
              Open Preview
            </button>
          </div>
        ) : (
          <div className={`text-[10px] break-words ${isFailed ? 'text-rose-700 dark:text-rose-300' : 'text-slate-500 dark:text-slate-400'}`}>
            {state.error_message || 'Preview unavailable until service is running and passes health verification.'}
          </div>
        )}

        {repairNote && (
          <div className="text-[10px] text-emerald-700 dark:text-emerald-400 break-words">{repairNote}</div>
        )}

        {actionError && (
          <div className="text-[10px] text-rose-600 dark:text-rose-400 break-words">{actionError}</div>
        )}

        {showLogs && (
          <div className="rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-950 text-slate-100 p-2 font-mono text-[10px] max-h-48 overflow-auto whitespace-pre-wrap break-words">
            {logsLoading ? 'Loading container logs…' : logsText || 'No logs available.'}
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2">
          {isAwaitingApproval && (
            <button
              type="button"
              disabled={Boolean(busy)}
              onClick={handleApproveAndRun}
              className="inline-flex items-center gap-1 rounded-md bg-violet-600 hover:bg-violet-700 px-2.5 py-1 text-[10px] font-semibold text-white disabled:opacity-40"
            >
              {busy === 'approve' ? <Loader2 className="h-3 w-3 animate-spin" /> : <Play className="h-3 w-3" />}
              Approve &amp; Run
            </button>
          )}
          {(isFailed || isStopped) && (
            <button
              type="button"
              disabled={Boolean(busy)}
              onClick={handleRequestFreshApproval}
              className="inline-flex items-center gap-1 rounded-md bg-violet-600 hover:bg-violet-700 px-2.5 py-1 text-[10px] font-semibold text-white disabled:opacity-40"
            >
              {busy === 'retry' ? <Loader2 className="h-3 w-3 animate-spin" /> : <Play className="h-3 w-3" />}
              Retry
            </button>
          )}
          {!isAwaitingApproval && (
            <button
              type="button"
              disabled={Boolean(busy)}
              onClick={handleAutoRepair}
              title="Inspect logs/blank screen, apply a minimal AI patch, and restart"
              className="inline-flex items-center gap-1 rounded-md bg-emerald-600 hover:bg-emerald-700 px-2.5 py-1 text-[10px] font-semibold text-white disabled:opacity-40"
            >
              {busy === 'repair' ? <Loader2 className="h-3 w-3 animate-spin" /> : <Wrench className="h-3 w-3" />}
              Auto-Repair
            </button>
          )}
          <button
            type="button"
            disabled={!isRunning || Boolean(busy)}
            onClick={handleStop}
            className="inline-flex items-center gap-1 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-1 text-[10px] font-medium text-slate-700 dark:text-slate-200 hover:bg-rose-50 hover:text-rose-700 dark:hover:bg-rose-950/40 dark:hover:text-rose-300 disabled:opacity-40"
          >
            {busy === 'stop' ? <Loader2 className="h-3 w-3 animate-spin" /> : <Square className="h-3 w-3" />}
            Stop
          </button>
          <button
            type="button"
            disabled={isAwaitingApproval || Boolean(busy)}
            onClick={handleRestart}
            className="inline-flex items-center gap-1 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-1 text-[10px] font-medium text-slate-700 dark:text-slate-200 hover:bg-violet-50 hover:text-violet-700 dark:hover:bg-violet-950/40 dark:hover:text-violet-300 disabled:opacity-40"
          >
            {busy === 'restart' ? <Loader2 className="h-3 w-3 animate-spin" /> : <RotateCw className="h-3 w-3" />}
            Restart
          </button>
          {!isAwaitingApproval && (
            <button
              type="button"
              disabled={logsLoading}
              onClick={handleToggleLogs}
              className="inline-flex items-center gap-1 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-1 text-[10px] font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-40"
            >
              <FileText className="h-3 w-3" />
              {showLogs ? 'Hide Logs' : 'View Logs'}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
