import { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  Box,
  CheckCircle2,
  Download,
  ExternalLink,
  Info,
  Loader2,
  Play,
  RefreshCw,
  RotateCw,
  ShieldAlert,
  ShieldCheck,
  Square,
} from 'lucide-react';
import { api } from '../services/api';

const SUPPORT_BADGE = {
  tested: 'border-emerald-800/70 bg-emerald-950/60 text-emerald-300',
  implemented: 'border-sky-800/70 bg-sky-950/60 text-sky-300',
  partially_supported: 'border-amber-800/70 bg-amber-950/60 text-amber-300',
  unsupported: 'border-rose-800/70 bg-rose-950/60 text-rose-300',
};

const DIAG_BADGE = {
  error: 'border-rose-800/70 bg-rose-950/40 text-rose-200',
  warning: 'border-amber-800/70 bg-amber-950/40 text-amber-200',
  info: 'border-sky-800/70 bg-sky-950/30 text-sky-200',
};

const MAX_POLL_TICKS = 15;
const POLL_INTERVAL_MS = 8000;

export default function UniversalProjectPanel({
  workspaceId,
  onOpenFile,
}) {
  const [analysis, setAnalysis] = useState(null);
  const [services, setServices] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [section, setSection] = useState('diagnostics'); // diagnostics | stacks | runtimes | services | context
  const [pendingPull, setPendingPull] = useState(null);
  const [pendingSvc, setPendingSvc] = useState(null);
  const [svcDraftOpts, setSvcDraftOpts] = useState({
    interService: false,
    outbound: false,
    loopbackPreview: false,
  });
  const [svcLogs, setSvcLogs] = useState(null);
  const [busyId, setBusyId] = useState('');

  const reqGenRef = useRef(0);
  const pollCountRef = useRef(0);

  // Reset all workspace-scoped state whenever workspaceId changes
  useEffect(() => {
    reqGenRef.current += 1;
    pollCountRef.current = 0;
    setAnalysis(null);
    setServices([]);
    setPendingPull(null);
    setPendingSvc(null);
    setSvcLogs(null);
    setError('');
    setBusyId('');
  }, [workspaceId]);

  const refresh = useCallback(async () => {
    if (!workspaceId) return;
    const gen = ++reqGenRef.current;
    setLoading(true);
    setError('');
    try {
      const [an, sv] = await Promise.all([
        api.analyzeWorkspaceUniversal(workspaceId),
        api.listWorkspaceServices(workspaceId),
      ]);
      if (gen !== reqGenRef.current) return;
      setAnalysis(an);
      setServices(sv?.services || []);
    } catch (err) {
      if (gen !== reqGenRef.current) return;
      setError(err?.message || 'Could not analyze project.');
    } finally {
      if (gen === reqGenRef.current) setLoading(false);
    }
  }, [workspaceId]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  // Bounded health polling only while any service is starting or running
  const hasActiveService = services.some((s) => s.status === 'starting' || s.status === 'running');
  useEffect(() => {
    if (!workspaceId || !hasActiveService) return;
    pollCountRef.current = 0;
    const activeWs = workspaceId;
    const genAtStart = reqGenRef.current;
    const timer = setInterval(async () => {
      if (pollCountRef.current >= MAX_POLL_TICKS || genAtStart !== reqGenRef.current) {
        clearInterval(timer);
        return;
      }
      pollCountRef.current += 1;
      try {
        const sv = await api.listWorkspaceServices(activeWs);
        if (genAtStart !== reqGenRef.current) return;
        setServices(sv?.services || []);
      } catch {
        // silent background poll failure
      }
    }, POLL_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [workspaceId, hasActiveService]);

  const requestPull = async (image) => {
    if (!image || busyId) return;
    setError('');
    setBusyId(`pull-req:${image}`);
    const gen = reqGenRef.current;
    try {
      const pending = await api.pullRuntimeImage(workspaceId, { image, approved: false });
      if (gen === reqGenRef.current) setPendingPull(pending);
    } catch (err) {
      if (gen === reqGenRef.current) setError(err?.message || 'Image pull request failed.');
    } finally {
      if (gen === reqGenRef.current) setBusyId('');
    }
  };

  const confirmPull = async () => {
    if (!pendingPull || busyId) return;
    const req = pendingPull;
    const gen = reqGenRef.current;
    setPendingPull(null);
    setBusyId(`pull:${req.image}`);
    setError('');
    try {
      await api.pullRuntimeImage(workspaceId, {
        image: req.image,
        approved: true,
        approval_id: req.id,
        request_hash: req.request_hash,
      });
      if (gen === reqGenRef.current) await refresh();
    } catch (err) {
      if (gen === reqGenRef.current) setError(err?.message || 'Approved image pull failed.');
    } finally {
      if (gen === reqGenRef.current) setBusyId('');
    }
  };

  const requestStartService = async (svc) => {
    const startCmd = (svc.commands || []).find((c) => c.stage === 'start' || c.stage === 'dev');
    if (!startCmd) {
      setError(`No start/dev command discovered for '${svc.name}'.`);
      return;
    }
    if (busyId) return;
    const wantLoopback = Boolean(svcDraftOpts.loopbackPreview && svc.ports?.length);
    const wantOutbound = Boolean(svcDraftOpts.outbound);
    const wantInter = Boolean(svcDraftOpts.interService);
    setError('');
    setBusyId(`svc-req:${svc.name}`);
    const gen = reqGenRef.current;
    try {
      const pending = await api.startWorkspaceService(workspaceId, {
        service_name: svc.name === 'root' ? 'app' : svc.name,
        subdir: svc.subdir || '.',
        runtime: svc.runtime || 'node',
        command: startCmd.command,
        container_port: svc.ports?.[0] || null,
        allow_inter_service_network: wantInter,
        allow_outbound_network: wantOutbound,
        allow_loopback_preview: wantLoopback,
        approved: false,
      });
      if (gen === reqGenRef.current) setPendingSvc({ ...pending, raw: svc });
    } catch (err) {
      if (gen === reqGenRef.current) setError(err?.message || 'Could not create service approval request.');
    } finally {
      if (gen === reqGenRef.current) setBusyId('');
    }
  };

  const confirmStartService = async () => {
    if (!pendingSvc || busyId) return;
    const req = pendingSvc;
    const gen = reqGenRef.current;
    setPendingSvc(null);
    setBusyId(`svc:${req.service_name}`);
    setError('');
    try {
      await api.startWorkspaceService(workspaceId, {
        service_name: req.service_name,
        subdir: req.subdir,
        runtime: req.runtime,
        command: req.command,
        container_port: req.container_port,
        allow_inter_service_network: Boolean(req.allow_inter_service_network),
        allow_outbound_network: Boolean(req.allow_outbound_network),
        allow_loopback_preview: Boolean(req.allow_loopback_preview),
        approved: true,
        approval_service_id: req.id,
        command_hash: req.command_hash,
      });
      if (gen === reqGenRef.current) {
        await refresh();
        setSection('services');
      }
    } catch (err) {
      if (gen === reqGenRef.current) setError(err?.message || 'Could not start service.');
    } finally {
      if (gen === reqGenRef.current) setBusyId('');
    }
  };

  const handleServiceAction = async (action, id) => {
    if (busyId) return;
    const gen = reqGenRef.current;
    setBusyId(`${action}:${id}`);
    setError('');
    try {
      if (action === 'stop') await api.stopWorkspaceService(workspaceId, id);
      else if (action === 'restart') await api.restartWorkspaceService(workspaceId, id);
      else if (action === 'health') await api.checkWorkspaceServiceHealth(workspaceId, id);
      else if (action === 'logs') {
        const res = await api.getWorkspaceServiceLogs(workspaceId, id);
        if (gen === reqGenRef.current) setSvcLogs({ id, text: res?.logs || '(no logs yet)' });
      }
      if (gen === reqGenRef.current) await refresh();
    } catch (err) {
      if (gen === reqGenRef.current) setError(err?.message || `Service ${action} failed.`);
    } finally {
      if (gen === reqGenRef.current) setBusyId('');
    }
  };

  const diagCount = analysis?.diagnostic_summary?.total || 0;
  const errCount = analysis?.diagnostic_summary?.errors || 0;
  const envExampleKeys = Object.entries(analysis?.environment_variables?.example_files || {});
  const envRefKeys = Object.entries(analysis?.environment_variables?.referenced_in_code || {});

  return (
    <div className="flex flex-col h-60 bg-slate-950 text-slate-200 text-[11px] overflow-hidden">
      <div className="flex flex-wrap items-center gap-1.5 px-2.5 py-1 bg-slate-900 border-b border-slate-800 shrink-0">
        {[
          ['diagnostics', `Diagnostics (${analysis ? (errCount ? `${errCount} err / ${diagCount}` : diagCount) : '…'})`],
          ['stacks', `Stacks & Commands (${(analysis?.services || []).length})`],
          ['runtimes', `Runtimes (${(analysis?.required_runtimes || []).length})`],
          ['services', `Services (${services.length})`],
          ['context', 'Facts & Env Keys'],
        ].map(([id, label]) => (
          <button
            key={id}
            type="button"
            onClick={() => setSection(id)}
            className={`rounded px-2 py-0.5 text-[10px] font-semibold ${
              section === id
                ? 'bg-violet-600/30 text-violet-200 border border-violet-700/60'
                : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            {label}
          </button>
        ))}
        <button
          type="button"
          onClick={refresh}
          disabled={loading}
          className="ml-auto inline-flex items-center gap-1 rounded border border-slate-700 px-2 py-0.5 text-[10px] text-slate-300 hover:bg-slate-800 disabled:opacity-50"
        >
          {loading ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
          Refresh
        </button>
      </div>

      {pendingPull && (
        <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1 bg-amber-950/60 border-b border-amber-800/60 text-amber-200 shrink-0">
          <span className="flex items-center gap-1.5">
            <ShieldCheck className="h-3.5 w-3.5 text-amber-400" />
            Approve pulling allowlisted image <code className="font-mono text-white">{pendingPull.image}</code>?
          </span>
          <div className="flex gap-1.5">
            <button type="button" onClick={confirmPull} disabled={Boolean(busyId)} className="rounded bg-emerald-600 hover:bg-emerald-700 px-2 py-0.5 text-[10px] font-semibold text-white disabled:opacity-50">
              Approve Pull
            </button>
            <button type="button" onClick={() => setPendingPull(null)} className="rounded bg-slate-700 hover:bg-slate-600 px-2 py-0.5 text-[10px]">
              Cancel
            </button>
          </div>
        </div>
      )}

      {pendingSvc && (
        <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 bg-amber-950/70 border-b border-amber-800/70 text-amber-100 shrink-0">
          <div className="flex flex-col gap-0.5 min-w-0">
            <span className="flex items-center gap-1.5 truncate">
              {pendingSvc.allow_outbound_network ? (
                <ShieldAlert className="h-3.5 w-3.5 text-rose-400 shrink-0" />
              ) : (
                <ShieldCheck className="h-3.5 w-3.5 text-amber-400 shrink-0" />
              )}
              Start <code className="font-mono text-white">{pendingSvc.service_name}</code> ({pendingSvc.runtime}):{' '}
              <code className="font-mono text-white">{pendingSvc.command}</code>
            </span>
            <span className="text-[10px] text-amber-200/90">
              Permissions:{' '}
              {pendingSvc.allow_outbound_network
                ? 'OUTBOUND INTERNET ENABLED (external network egress permitted)'
                : pendingSvc.allow_inter_service_network
                  ? 'Workspace-internal --internal bridge (NO outbound internet)'
                  : 'Network completely disabled (--network none)'}
              {pendingSvc.allow_loopback_preview ? ` · Loopback preview 127.0.0.1 -> :${pendingSvc.container_port}` : ''}
            </span>
          </div>
          <div className="flex gap-1.5">
            <button type="button" onClick={confirmStartService} disabled={Boolean(busyId)} className="rounded bg-emerald-600 hover:bg-emerald-700 px-2 py-0.5 text-[10px] font-semibold text-white disabled:opacity-50">
              Approve Start
            </button>
            <button type="button" onClick={() => setPendingSvc(null)} className="rounded bg-slate-700 hover:bg-slate-600 px-2 py-0.5 text-[10px]">
              Cancel
            </button>
          </div>
        </div>
      )}

      <div className="flex-1 overflow-y-auto p-2.5 space-y-2">
        {error && (
          <div className="rounded border border-rose-800/70 bg-rose-950/40 px-2.5 py-1 text-rose-300">{error}</div>
        )}

        {section === 'diagnostics' && (
          <div className="space-y-1.5">
            {loading && !analysis ? (
              <div className="flex items-center gap-1.5 text-slate-400">
                <Loader2 className="h-3.5 w-3.5 animate-spin" /> Analyzing project structure…
              </div>
            ) : !analysis ? (
              <div className="text-slate-400">
                {error ? 'Analysis unavailable due to an error.' : 'No analysis loaded yet.'}
              </div>
            ) : (analysis.diagnostics || []).length === 0 ? (
              <div className="flex items-center gap-1.5 text-emerald-300">
                <CheckCircle2 className="h-3.5 w-3.5" /> No static structural issues detected.
              </div>
            ) : (
              analysis.diagnostics.map((d, idx) => (
                <div key={idx} className={`rounded border px-2.5 py-1.5 ${DIAG_BADGE[d.severity] || DIAG_BADGE.info}`}>
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold uppercase text-[9px] tracking-wide">{d.severity} · {d.code}</span>
                    {d.file && onOpenFile && (
                      <button
                        type="button"
                        onClick={() => onOpenFile(d.file)}
                        className="font-mono text-[10px] underline hover:text-white"
                      >
                        {d.file}
                      </button>
                    )}
                  </div>
                  <div className="mt-0.5">{d.message}</div>
                  {d.recommended_action && (
                    <div className="mt-0.5 text-[10px] opacity-80">Suggested: {d.recommended_action}</div>
                  )}
                </div>
              ))
            )}
          </div>
        )}

        {section === 'stacks' && (
          <div className="space-y-2">
            {!analysis ? (
              <div className="text-slate-400">{loading ? 'Detecting stacks…' : 'No stack analysis loaded.'}</div>
            ) : (
              <>
                <div className="flex flex-wrap items-center gap-2 rounded border border-slate-800 bg-slate-900/50 px-2 py-1 text-[10px]">
                  <span className="text-slate-400 font-semibold">Service permissions:</span>
                  <label className="inline-flex items-center gap-1 text-slate-300 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={svcDraftOpts.interService}
                      onChange={(e) => setSvcDraftOpts((p) => ({ ...p, interService: e.target.checked }))}
                    />
                    Internal workspace bridge (no internet)
                  </label>
                  <label className="inline-flex items-center gap-1 text-amber-200 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={svcDraftOpts.outbound}
                      onChange={(e) => setSvcDraftOpts((p) => ({ ...p, outbound: e.target.checked, loopbackPreview: e.target.checked ? p.loopbackPreview : false }))}
                    />
                    Allow outbound internet
                  </label>
                  <label className="inline-flex items-center gap-1 text-slate-300 cursor-pointer" title="On Docker Desktop, --internal networks block -p 127.0.0.1 host forwarding; outbound permission must be enabled separately.">
                    <input
                      type="checkbox"
                      checked={svcDraftOpts.loopbackPreview}
                      disabled={!svcDraftOpts.outbound}
                      onChange={(e) => setSvcDraftOpts((p) => ({ ...p, loopbackPreview: e.target.checked }))}
                    />
                    Loopback preview (127.0.0.1)
                  </label>
                </div>
                <div className="flex flex-wrap gap-1.5 text-[10px]">
                  <span className="rounded border border-slate-700 bg-slate-900 px-1.5 py-0.5">
                    Arch: <strong>{analysis.profile?.architecture}</strong>
                  </span>
                  {(analysis.profile?.languages || []).map((l) => (
                    <span key={l} className="rounded border border-slate-700 bg-slate-900 px-1.5 py-0.5">{l}</span>
                  ))}
                  {Object.entries(analysis.runtime_versions || {}).map(([k, v]) => (
                    <span key={k} className="rounded border border-sky-900/60 bg-sky-950/30 px-1.5 py-0.5 text-sky-300">
                      {k}: {v}
                    </span>
                  ))}
                </div>
                {(analysis.services || []).length === 0 ? (
                  <div className="text-slate-400">No service manifests detected in this workspace.</div>
                ) : (
                  analysis.services.map((svc) => (
                    <div key={svc.subdir} className="rounded border border-slate-800 bg-slate-900/60 p-2 space-y-1">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5">
                          <Box className="h-3.5 w-3.5 text-sky-400" />
                          <span className="font-semibold text-white">{svc.name}</span>
                          <span className="font-mono text-[10px] text-slate-400">({svc.subdir})</span>
                          <span className={`rounded border px-1.5 py-0.2 text-[9px] ${SUPPORT_BADGE[svc.support_status] || SUPPORT_BADGE.implemented}`}>
                            {svc.support_status}
                          </span>
                          {svc.ports?.length > 0 && (
                            <span className="text-[10px] text-slate-400">port {svc.ports.join(', ')}</span>
                          )}
                        </div>
                        {(svc.commands || []).some((c) => c.stage === 'start' || c.stage === 'dev') && (
                          <button
                            type="button"
                            onClick={() => requestStartService(svc)}
                            disabled={Boolean(busyId)}
                            className="inline-flex items-center gap-1 rounded bg-emerald-700/80 hover:bg-emerald-600 px-2 py-0.5 text-[10px] font-semibold text-white disabled:opacity-50"
                          >
                            {busyId === `svc-req:${svc.name}` ? <Loader2 className="h-2.5 w-2.5 animate-spin" /> : <Play className="h-2.5 w-2.5" />}
                            Start Service
                          </button>
                        )}
                      </div>
                      <div className="flex flex-wrap gap-1">
                        {(svc.commands || []).map((c, ci) => (
                          <span
                            key={ci}
                            title={`Discovered from ${c.source}${c.requires_network ? ' (network required)' : ''}`}
                            className="inline-flex items-center gap-1 rounded border border-slate-700 bg-slate-950 px-1.5 py-0.5 font-mono text-[10px] text-slate-300"
                          >
                            {c.stage}: {c.command}
                            {c.requires_network && <AlertTriangle className="h-2.5 w-2.5 text-amber-400" />}
                          </span>
                        ))}
                      </div>
                    </div>
                  ))
                )}
              </>
            )}
          </div>
        )}

        {section === 'runtimes' && (
          <div className="space-y-1.5">
            {(analysis?.required_runtimes || []).length === 0 ? (
              <div className="text-slate-400">
                {loading ? 'Checking runtimes…' : 'No specific runtimes detected for this workspace.'}
              </div>
            ) : (
              analysis.required_runtimes.map((rt) => (
                <div key={rt.id} className="flex flex-wrap items-center justify-between gap-2 rounded border border-slate-800 bg-slate-900/60 px-2.5 py-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-semibold text-white">{rt.label}</span>
                    <code className="font-mono text-[10px] text-slate-400">{rt.image || 'no pinned image'}</code>
                    <span className={`rounded border px-1.5 py-0.2 text-[9px] ${SUPPORT_BADGE[rt.support_status] || ''}`}>
                      {rt.support_status}
                    </span>
                    <span className="text-[10px] text-slate-400">image: <strong>{rt.image_status}</strong></span>
                  </div>
                  {rt.pullable && rt.image_status === 'missing' && (
                    <button
                      type="button"
                      onClick={() => requestPull(rt.image)}
                      disabled={Boolean(busyId)}
                      className="inline-flex items-center gap-1 rounded bg-sky-600 hover:bg-sky-500 px-2 py-0.5 text-[10px] font-semibold text-white disabled:opacity-50"
                    >
                      {busyId === `pull:${rt.image}` ? <Loader2 className="h-2.5 w-2.5 animate-spin" /> : <Download className="h-2.5 w-2.5" />}
                      Request Pull
                    </button>
                  )}
                </div>
              ))
            )}
          </div>
        )}

        {section === 'services' && (
          <div className="space-y-1.5">
            {services.length === 0 ? (
              <div className="text-slate-400">No managed service containers started for this workspace yet.</div>
            ) : (
              services.map((s) => (
                <div key={s.id} className="rounded border border-slate-800 bg-slate-900/60 px-2.5 py-1.5 space-y-1">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-semibold text-white">{s.service_name}</span>
                      <span className="font-mono text-[10px] text-sky-300">{s.status}</span>
                      <span className="text-[10px] text-slate-400">health: {s.health_status}</span>
                      <span className="text-[10px] text-slate-500">
                        net: {s.allow_outbound_network ? 'outbound' : s.allow_inter_service_network ? 'internal' : 'none'}
                      </span>
                      {s.preview_url && (
                        <a
                          href={s.preview_url}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex items-center gap-1 text-[10px] text-emerald-300 underline"
                        >
                          {s.preview_url} <ExternalLink className="h-2.5 w-2.5" />
                        </a>
                      )}
                    </div>
                    <div className="flex items-center gap-1">
                      <button type="button" disabled={Boolean(busyId)} onClick={() => handleServiceAction('health', s.id)} className="rounded border border-slate-700 px-1.5 py-0.5 text-[10px] hover:bg-slate-800 disabled:opacity-50">
                        {busyId === `health:${s.id}` ? 'Checking…' : 'Health'}
                      </button>
                      <button type="button" disabled={Boolean(busyId)} onClick={() => handleServiceAction('logs', s.id)} className="rounded border border-slate-700 px-1.5 py-0.5 text-[10px] hover:bg-slate-800 disabled:opacity-50">
                        {busyId === `logs:${s.id}` ? 'Loading…' : 'Logs'}
                      </button>
                      <button type="button" disabled={Boolean(busyId)} onClick={() => handleServiceAction('restart', s.id)} className="inline-flex items-center gap-0.5 rounded border border-slate-700 px-1.5 py-0.5 text-[10px] hover:bg-slate-800 disabled:opacity-50">
                        <RotateCw className="h-2.5 w-2.5" /> Restart
                      </button>
                      <button type="button" disabled={Boolean(busyId)} onClick={() => handleServiceAction('stop', s.id)} className="inline-flex items-center gap-0.5 rounded bg-rose-700/80 hover:bg-rose-600 px-1.5 py-0.5 text-[10px] text-white disabled:opacity-50">
                        <Square className="h-2.5 w-2.5" /> Stop
                      </button>
                    </div>
                  </div>
                  {s.error_message && <div className="text-[10px] text-rose-300">{s.error_message}</div>}
                </div>
              ))
            )}
            {svcLogs && (
              <pre className="rounded border border-slate-800 bg-black/70 p-2 font-mono text-[10px] text-slate-300 max-h-28 overflow-auto whitespace-pre-wrap">
                {svcLogs.text}
              </pre>
            )}
          </div>
        )}

        {section === 'context' && (
          <div className="space-y-2 text-[10px]">
            {!analysis ? (
              <div className="text-slate-400">Load analysis to inspect verified facts, assumptions, and environment variable names.</div>
            ) : (
              <>
                <div className="rounded border border-slate-800 bg-slate-900/50 p-2">
                  <div className="font-semibold text-emerald-300 flex items-center gap-1 mb-1">
                    <CheckCircle2 className="h-3 w-3" /> Verified Facts
                  </div>
                  <ul className="list-disc list-inside space-y-0.5 text-slate-300">
                    {(analysis.verified_facts || []).map((f, i) => <li key={i}>{f}</li>)}
                  </ul>
                </div>
                <div className="rounded border border-slate-800 bg-slate-900/50 p-2">
                  <div className="font-semibold text-amber-300 flex items-center gap-1 mb-1">
                    <Info className="h-3 w-3" /> Assumptions / Unverified Runtime
                  </div>
                  <ul className="list-disc list-inside space-y-0.5 text-slate-300">
                    {(analysis.assumptions || []).map((a, i) => <li key={i}>{a}</li>)}
                  </ul>
                </div>
                <div className="rounded border border-slate-800 bg-slate-900/50 p-2">
                  <div className="font-semibold text-sky-300 mb-1">Environment Variable Names Only (values never exposed)</div>
                  {envExampleKeys.length === 0 && envRefKeys.length === 0 ? (
                    <div className="text-slate-400">No environment variable names discovered.</div>
                  ) : (
                    <div className="space-y-1 font-mono text-slate-300">
                      {envExampleKeys.map(([f, ks]) => (
                        <div key={f}><span className="text-slate-400">{f}:</span> {ks.join(', ')}</div>
                      ))}
                      {envRefKeys.map(([f, ks]) => (
                        <div key={f}><span className="text-slate-400">{f} (referenced):</span> {ks.join(', ')}</div>
                      ))}
                    </div>
                  )}
                </div>
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
