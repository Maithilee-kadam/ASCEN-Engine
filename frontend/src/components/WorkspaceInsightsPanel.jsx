import { useMemo, useState } from 'react';
import {
  Activity,
  AlertCircle,
  AlertTriangle,
  GitBranch,
  Loader2,
  Network,
  RefreshCw,
} from 'lucide-react';
import { api } from '../services/api';
import { MermaidBlock } from './RichVisualBlocks';

function sanitizeId(raw, fallback) {
  const cleaned = String(raw || '')
    .replace(/[^A-Za-z0-9_]/g, '_')
    .replace(/^_+/, '')
    .slice(0, 24);
  return cleaned || fallback;
}

function sanitizeLabel(raw) {
  return String(raw || '')
    .replace(/["[\]{}()<>]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 28);
}

function buildArchitectureMermaid(apiMap, summary) {
  const lines = ['flowchart LR'];
  const links = Array.isArray(apiMap?.links) ? apiMap.links : [];
  const endpoints = Array.isArray(apiMap?.endpoints) ? apiMap.endpoints : [];
  const models = Array.isArray(apiMap?.database_models) ? apiMap.database_models : [];
  const addedEdges = new Set();

  const pushEdge = (fromId, fromLabel, toId, toLabel, edgeLabel = '') => {
    const key = `${fromId}->${toId}:${edgeLabel}`;
    if (addedEdges.has(key) || addedEdges.size >= 12) return;
    addedEdges.add(key);
    const arrow = edgeLabel ? `-->|${sanitizeLabel(edgeLabel)}|` : '-->';
    lines.push(`  ${fromId}["${sanitizeLabel(fromLabel)}"] ${arrow} ${toId}["${sanitizeLabel(toLabel)}"]`);
  };

  if (links.length > 0) {
    links.slice(0, 10).forEach((lk, i) => {
      const fe = lk.frontend_file || lk.from || lk.caller || `UI_${i}`;
      const be = lk.backend_file || lk.to || lk.handler || `API_${i}`;
      const feName = String(fe).split('/').pop();
      const beName = String(be).split('/').pop();
      const label = lk.backend_path || lk.frontend_path || lk.backend_method || '';
      pushEdge(sanitizeId(feName, `fe_${i}`), feName, sanitizeId(beName, `be_${i}`), beName, label);
    });
  } else if (endpoints.length > 0) {
    const apiNode = 'API';
    lines.push(`  Client["Client / Frontend"] --> ${apiNode}["Backend API (${endpoints.length})"]`);
    if (models.length > 0) {
      lines.push(`  ${apiNode} --> DB["Models / Data (${models.length})"]`);
    }
  } else if (summary?.entry_points?.length) {
    summary.entry_points.slice(0, 3).forEach((ep, i) => {
      const name = String(ep).split('/').pop();
      lines.push(`  EP_${i}["${sanitizeLabel(name)}"]`);
    });
  } else {
    return null;
  }

  return lines.length > 1 ? lines.join('\n') : null;
}

/**
 * Real-data Project Insights panel rendered inside the Explorer Info tab.
 * Uses only existing read-only backend endpoints (/universal/analyze, /api-map, /related).
 * Never fabricates architecture, metrics, or runtime verification status.
 */
export default function WorkspaceInsightsPanel({
  workspaceId,
  activeFilePath,
  relatedInfo,
  summary,
  onOpenFile,
}) {
  const [activeTool, setActiveTool] = useState(null); // 'health' | 'arch' | 'deps' | null
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState('');
  const [healthReport, setHealthReport] = useState(null);
  const [apiMap, setApiMap] = useState(null);

  const loadHealth = async () => {
    setActiveTool('health');
    setLoading(true);
    setErr('');
    try {
      const data = await api.analyzeWorkspaceUniversal(workspaceId);
      setHealthReport(data);
    } catch (e) {
      setErr(e?.message || 'Could not load project health report.');
    } finally {
      setLoading(false);
    }
  };

  const loadArch = async () => {
    setActiveTool('arch');
    setLoading(true);
    setErr('');
    try {
      const data = await api.getWorkspaceApiMap(workspaceId);
      setApiMap(data);
    } catch (e) {
      setErr(e?.message || 'Could not load API & architecture map.');
    } finally {
      setLoading(false);
    }
  };

  const mermaidSrc = useMemo(
    () => (apiMap ? buildArchitectureMermaid(apiMap, summary) : null),
    [apiMap, summary]
  );

  return (
    <div className="space-y-2 border-t border-slate-200 dark:border-slate-800 pt-2">
      <div className="text-[10px] font-semibold uppercase tracking-wide text-slate-500">
        Insights & Diagrams
      </div>
      <div className="grid grid-cols-1 gap-1">
        <button
          type="button"
          onClick={loadHealth}
          className={`flex items-center justify-between rounded-lg border px-2 py-1.5 text-[10px] font-medium transition-colors ${
            activeTool === 'health'
              ? 'border-violet-400 bg-violet-50 text-violet-700 dark:border-violet-700 dark:bg-violet-950/40 dark:text-violet-200'
              : 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 hover:border-violet-300 dark:hover:border-violet-700'
          }`}
        >
          <span className="inline-flex items-center gap-1.5">
            <Activity className="h-3 w-3 text-violet-500" />
            Project Health Report
          </span>
          {healthReport?.diagnostic_summary && (
            <span className="font-mono text-[9px] text-slate-500">
              {healthReport.diagnostic_summary.errors}E/{healthReport.diagnostic_summary.warnings}W
            </span>
          )}
        </button>

        <button
          type="button"
          onClick={loadArch}
          className={`flex items-center justify-between rounded-lg border px-2 py-1.5 text-[10px] font-medium transition-colors ${
            activeTool === 'arch'
              ? 'border-sky-400 bg-sky-50 text-sky-700 dark:border-sky-700 dark:bg-sky-950/40 dark:text-sky-200'
              : 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 hover:border-sky-300 dark:hover:border-sky-700'
          }`}
        >
          <span className="inline-flex items-center gap-1.5">
            <Network className="h-3 w-3 text-sky-500" />
            Architecture Diagram
          </span>
          {summary?.link_count > 0 && (
            <span className="font-mono text-[9px] text-slate-500">
              {summary.link_count} links
            </span>
          )}
        </button>

        <button
          type="button"
          onClick={() => setActiveTool((v) => (v === 'deps' ? null : 'deps'))}
          className={`flex items-center justify-between rounded-lg border px-2 py-1.5 text-[10px] font-medium transition-colors ${
            activeTool === 'deps'
              ? 'border-emerald-400 bg-emerald-50 text-emerald-700 dark:border-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-200'
              : 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 hover:border-emerald-300 dark:hover:border-emerald-700'
          }`}
        >
          <span className="inline-flex items-center gap-1.5">
            <GitBranch className="h-3 w-3 text-emerald-500" />
            File Dependency Graph
          </span>
          {relatedInfo && (
            <span className="font-mono text-[9px] text-slate-500">
              {(relatedInfo.imports?.length || 0) + (relatedInfo.imported_by?.length || 0)}
            </span>
          )}
        </button>
      </div>

      {loading && (
        <div className="flex items-center gap-1.5 text-[10px] text-slate-400 py-1">
          <Loader2 className="h-3 w-3 animate-spin" /> Inspecting project…
        </div>
      )}

      {err && (
        <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/30 p-2 text-[10px] text-rose-700 dark:text-rose-300">
          {err}
        </div>
      )}

      {!loading && activeTool === 'health' && healthReport && (
        <div className="space-y-2 rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-2 text-[10px]">
          <div className="flex items-center justify-between">
            <span className="font-semibold text-slate-800 dark:text-slate-100">Static Diagnostics</span>
            <button
              type="button"
              onClick={loadHealth}
              className="text-slate-400 hover:text-slate-700 dark:hover:text-white"
              title="Refresh health report"
            >
              <RefreshCw className="h-2.5 w-2.5" />
            </button>
          </div>
          <div className="grid grid-cols-2 gap-1 text-[10px]">
            <div className="rounded bg-slate-50 dark:bg-slate-950 px-1.5 py-1">
              Errors: <strong className="text-rose-600 dark:text-rose-400">{healthReport.diagnostic_summary?.errors ?? 0}</strong>
            </div>
            <div className="rounded bg-slate-50 dark:bg-slate-950 px-1.5 py-1">
              Warnings: <strong className="text-amber-600 dark:text-amber-400">{healthReport.diagnostic_summary?.warnings ?? 0}</strong>
            </div>
          </div>
          {healthReport.diagnostics?.length ? (
            <div className="max-h-48 overflow-y-auto space-y-1.5 pr-0.5">
              {healthReport.diagnostics.slice(0, 15).map((d, i) => (
                <div
                  key={`${d.code || d.category || i}-${i}`}
                  className="rounded border border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950 p-1.5 space-y-0.5"
                >
                  <div className="flex items-center gap-1 font-semibold">
                    {d.severity === 'error' ? (
                      <AlertCircle className="h-3 w-3 shrink-0 text-rose-500" />
                    ) : (
                      <AlertTriangle className="h-3 w-3 shrink-0 text-amber-500" />
                    )}
                    <span className="truncate">{d.message}</span>
                  </div>
                  {d.file && (
                    <button
                      type="button"
                      onClick={() => onOpenFile?.(d.file)}
                      className="font-mono text-[9px] text-blue-700 dark:text-sky-300 hover:underline truncate block max-w-full"
                    >
                      {d.file}
                    </button>
                  )}
                  {d.recommended_action && (
                    <div className="text-[9px] text-slate-500 dark:text-slate-400">
                      {d.recommended_action}
                    </div>
                  )}
                </div>
              ))}
            </div>
          ) : (
            <div className="text-emerald-700 dark:text-emerald-400">
              No static structural diagnostics reported.
            </div>
          )}
          {healthReport.import_health && (
            <div className="text-[9px] text-slate-500">
              Imports: {healthReport.import_health.missing_count} missing · {healthReport.import_health.circular_count} cycle(s)
            </div>
          )}
        </div>
      )}

      {!loading && activeTool === 'arch' && apiMap && (
        <div className="space-y-1.5 text-[10px]">
          {mermaidSrc ? (
            <MermaidBlock raw={mermaidSrc} />
          ) : (
            <div className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-2 text-slate-500">
              No frontend/backend links or API endpoints were detected in this workspace yet.
            </div>
          )}
          <div className="text-[9px] text-slate-500">
            Endpoints: {apiMap.endpoints?.length || 0} · Models: {apiMap.database_models?.length || 0} · Links: {apiMap.links?.length || 0}
          </div>
        </div>
      )}

      {activeTool === 'deps' && (
        <div className="space-y-1.5 rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-2 text-[10px]">
          {activeFilePath ? (
            <>
              <div className="font-mono text-[9px] font-semibold text-slate-700 dark:text-slate-200 truncate">
                {activeFilePath}
              </div>
              <div>
                <div className="text-[9px] font-semibold text-slate-500">Imports ({relatedInfo?.imports?.length || 0})</div>
                {relatedInfo?.imports?.length ? (
                  relatedInfo.imports.map((p) => (
                    <button
                      key={p}
                      type="button"
                      onClick={() => onOpenFile?.(p)}
                      className="block w-full truncate text-left font-mono text-[9px] text-blue-700 dark:text-sky-300 hover:underline"
                    >
                      → {p}
                    </button>
                  ))
                ) : (
                  <div className="text-[9px] text-slate-400">None detected</div>
                )}
              </div>
              <div>
                <div className="text-[9px] font-semibold text-slate-500">Imported by ({relatedInfo?.imported_by?.length || 0})</div>
                {relatedInfo?.imported_by?.length ? (
                  relatedInfo.imported_by.map((p) => (
                    <button
                      key={p}
                      type="button"
                      onClick={() => onOpenFile?.(p)}
                      className="block w-full truncate text-left font-mono text-[9px] text-violet-700 dark:text-violet-300 hover:underline"
                    >
                      ← {p}
                    </button>
                  ))
                ) : (
                  <div className="text-[9px] text-slate-400">None detected</div>
                )}
              </div>
              {relatedInfo?.missing_imports?.length > 0 && (
                <div className="text-[9px] text-amber-600 dark:text-amber-400">
                  Missing: {relatedInfo.missing_imports.join(', ')}
                </div>
              )}
              {relatedInfo?.circular_imports?.length > 0 && (
                <div className="text-[9px] text-rose-600 dark:text-rose-400">
                  Cycle(s): {relatedInfo.circular_imports.length}
                </div>
              )}
            </>
          ) : (
            <div className="text-slate-400">Select a file in the Explorer to inspect its dependencies.</div>
          )}
        </div>
      )}
    </div>
  );
}
