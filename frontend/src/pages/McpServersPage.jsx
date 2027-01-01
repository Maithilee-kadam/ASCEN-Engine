import { useCallback, useEffect, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Globe,
  Loader2,
  Plug,
  Plus,
  RefreshCw,
  ShieldAlert,
  Terminal,
  Trash2,
  Wrench,
} from 'lucide-react';
import { api } from '../services/api';

function StatusBadge({ status }) {
  if (status === 'connected') {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-emerald-50 dark:bg-emerald-950/50 border border-emerald-200 dark:border-emerald-800/60 px-2 py-0.5 text-[11px] font-medium text-emerald-700 dark:text-emerald-300">
        <CheckCircle2 className="h-3 w-3" />
        Connected
      </span>
    );
  }
  if (status === 'error') {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-rose-50 dark:bg-rose-950/50 border border-rose-200 dark:border-rose-800/60 px-2 py-0.5 text-[11px] font-medium text-rose-700 dark:text-rose-300">
        <AlertCircle className="h-3 w-3" />
        Error
      </span>
    );
  }
  if (status === 'disabled') {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-slate-100 dark:bg-slate-800 px-2 py-0.5 text-[11px] font-medium text-slate-600 dark:text-slate-400">
        Disabled
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 rounded-full bg-amber-50 dark:bg-amber-950/40 border border-amber-200 dark:border-amber-800/60 px-2 py-0.5 text-[11px] font-medium text-amber-700 dark:text-amber-300">
      Pending
    </span>
  );
}

const EMPTY_FORM = {
  name: '',
  slug: '',
  transport: 'http',
  url: '',
  bearerToken: '',
  command: 'npx',
  argsText: 'shadcn@latest mcp',
  cwd: '',
};

export default function McpServersPage() {
  const [servers, setServers] = useState([]);
  const [stdioEnabled, setStdioEnabled] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [syncingId, setSyncingId] = useState(null);
  const [expandedIds, setExpandedIds] = useState({});
  const [form, setForm] = useState(EMPTY_FORM);

  const loadServers = useCallback(async () => {
    setError('');
    try {
      const data = await api.listMcpServers();
      setServers(Array.isArray(data?.servers) ? data.servers : []);
      setStdioEnabled(Boolean(data?.stdio_enabled));
    } catch (err) {
      setError(err?.message || 'Failed to load MCP servers.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadServers();
  }, [loadServers]);

  const applyReactBitsPreset = () => {
    setForm({
      name: 'React Bits (shadcn MCP)',
      slug: 'reactbits',
      transport: 'stdio',
      url: '',
      bearerToken: '',
      command: 'npx',
      argsText: 'shadcn@latest mcp',
      cwd: '',
    });
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');
    setSaving(true);
    try {
      const payload = {
        name: form.name.trim(),
        slug: form.slug.trim() || undefined,
        transport: form.transport,
        auto_sync: true,
      };
      if (form.transport === 'http') {
        payload.url = form.url.trim();
        if (form.bearerToken.trim()) {
          payload.headers = { Authorization: `Bearer ${form.bearerToken.trim()}` };
        }
      } else {
        payload.command = form.command.trim();
        payload.args = form.argsText
          .split(/\s+/)
          .map((s) => s.trim())
          .filter(Boolean);
        if (form.cwd.trim()) {
          payload.cwd = form.cwd.trim();
        }
      }
      await api.createMcpServer(payload);
      setForm(EMPTY_FORM);
      await loadServers();
    } catch (err) {
      setError(err?.message || 'Could not add MCP server.');
    } finally {
      setSaving(false);
    }
  };

  const handleSync = async (serverId) => {
    setError('');
    setSyncingId(serverId);
    try {
      await api.syncMcpServer(serverId);
      await loadServers();
    } catch (err) {
      setError(err?.message || 'Failed to sync MCP server tools.');
      await loadServers();
    } finally {
      setSyncingId(null);
    }
  };

  const handleToggle = async (srv) => {
    setError('');
    try {
      await api.updateMcpServer(srv.id, { is_enabled: !srv.is_enabled });
      await loadServers();
    } catch (err) {
      setError(err?.message || 'Could not update MCP server.');
    }
  };

  const handleDelete = async (serverId) => {
    setError('');
    try {
      await api.deleteMcpServer(serverId);
      setServers((prev) => prev.filter((s) => s.id !== serverId));
    } catch (err) {
      setError(err?.message || 'Could not delete MCP server.');
    }
  };

  const toggleExpand = (id) => {
    setExpandedIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  return (
    <div className="h-full overflow-y-auto bg-slate-50/50 dark:bg-slate-950 p-6 sm:p-8">
      <div className="mx-auto max-w-4xl space-y-6">
        <header className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
          <div>
            <div className="flex items-center gap-2.5">
              <div className="flex h-9 w-9 items-center justify-center rounded-xl ascen-gradient text-white shadow-soft">
                <Plug className="h-4 w-4" />
              </div>
              <h1 className="text-xl font-bold text-slate-900 dark:text-white">
                MCP Servers
              </h1>
            </div>
            <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
              Connect external Model Context Protocol (MCP) servers so ASCEN Engine&apos;s chat agent can discover and call their tools automatically.
            </p>
          </div>
          <button
            type="button"
            onClick={applyReactBitsPreset}
            className="self-start sm:self-auto inline-flex items-center gap-1.5 rounded-xl border border-violet-200 dark:border-violet-800/60 bg-violet-50/70 dark:bg-violet-950/40 px-3 py-2 text-xs font-medium text-violet-700 dark:text-violet-300 hover:bg-violet-100 dark:hover:bg-violet-900/50 transition-colors"
          >
            <Plus className="h-3.5 w-3.5" />
            Load React Bits Preset
          </button>
        </header>

        {error && (
          <div className="flex items-start gap-2 rounded-2xl border border-rose-200 dark:border-rose-800/60 bg-rose-50 dark:bg-rose-950/30 px-4 py-3 text-xs text-rose-700 dark:text-rose-300">
            <AlertCircle className="h-4 w-4 shrink-0 mt-0.5" />
            <span>{error}</span>
          </div>
        )}

        {/* Add MCP Server Form */}
        <form
          onSubmit={handleSubmit}
          className="rounded-3xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 space-y-4 shadow-card"
        >
          <div className="flex items-center justify-between gap-3">
            <h2 className="text-sm font-semibold text-slate-900 dark:text-white">
              Add MCP Server
            </h2>
            <div className="inline-flex rounded-xl border border-slate-200 dark:border-slate-700 p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setForm((f) => ({ ...f, transport: 'http' }))}
                className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 font-medium transition-colors ${
                  form.transport === 'http'
                    ? 'bg-slate-900 text-white dark:bg-white dark:text-slate-900'
                    : 'text-slate-600 dark:text-slate-400'
                }`}
              >
                <Globe className="h-3 w-3" />
                HTTP
              </button>
              <button
                type="button"
                onClick={() => setForm((f) => ({ ...f, transport: 'stdio' }))}
                className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 font-medium transition-colors ${
                  form.transport === 'stdio'
                    ? 'bg-slate-900 text-white dark:bg-white dark:text-slate-900'
                    : 'text-slate-600 dark:text-slate-400'
                }`}
              >
                <Terminal className="h-3 w-3" />
                Stdio
              </button>
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <label className="space-y-1 text-xs">
              <span className="font-medium text-slate-700 dark:text-slate-300">Server Name</span>
              <input
                type="text"
                required
                value={form.name}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                placeholder="e.g. Context7 or React Bits"
                className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 px-3 py-2 text-sm text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-violet-500/40"
              />
            </label>
            <label className="space-y-1 text-xs">
              <span className="font-medium text-slate-700 dark:text-slate-300">Slug (optional)</span>
              <input
                type="text"
                value={form.slug}
                onChange={(e) => setForm((f) => ({ ...f, slug: e.target.value }))}
                placeholder="e.g. reactbits"
                className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 px-3 py-2 text-sm font-mono text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-violet-500/40"
              />
            </label>
          </div>

          {form.transport === 'http' ? (
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <label className="space-y-1 text-xs">
                <span className="font-medium text-slate-700 dark:text-slate-300">MCP Endpoint URL</span>
                <input
                  type="url"
                  required
                  value={form.url}
                  onChange={(e) => setForm((f) => ({ ...f, url: e.target.value }))}
                  placeholder="https://example.com/mcp"
                  className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 px-3 py-2 text-sm font-mono text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-violet-500/40"
                />
              </label>
              <label className="space-y-1 text-xs">
                <span className="font-medium text-slate-700 dark:text-slate-300">Bearer Token (encrypted, optional)</span>
                <input
                  type="password"
                  value={form.bearerToken}
                  onChange={(e) => setForm((f) => ({ ...f, bearerToken: e.target.value }))}
                  placeholder="Optional auth token"
                  className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 px-3 py-2 text-sm text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-violet-500/40"
                />
              </label>
            </div>
          ) : (
            <div className="space-y-3">
              {!stdioEnabled && (
                <div className="flex items-start gap-2 rounded-xl border border-amber-200 dark:border-amber-800/60 bg-amber-50/70 dark:bg-amber-950/30 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200">
                  <ShieldAlert className="h-4 w-4 shrink-0 mt-0.5" />
                  <span>
                    Local stdio MCP servers (like <code className="font-mono">npx shadcn@latest mcp</code> for React Bits) are disabled by default. Set <code className="font-mono">MCP_ALLOW_STDIO=true</code> in <code className="font-mono">backend/.env</code> and restart the backend to enable them.
                  </span>
                </div>
              )}
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                <label className="space-y-1 text-xs">
                  <span className="font-medium text-slate-700 dark:text-slate-300">Command</span>
                  <input
                    type="text"
                    required
                    value={form.command}
                    onChange={(e) => setForm((f) => ({ ...f, command: e.target.value }))}
                    placeholder="npx"
                    className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 px-3 py-2 text-sm font-mono text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-violet-500/40"
                  />
                </label>
                <label className="space-y-1 text-xs sm:col-span-2">
                  <span className="font-medium text-slate-700 dark:text-slate-300">Arguments (space-separated)</span>
                  <input
                    type="text"
                    value={form.argsText}
                    onChange={(e) => setForm((f) => ({ ...f, argsText: e.target.value }))}
                    placeholder="shadcn@latest mcp"
                    className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 px-3 py-2 text-sm font-mono text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-violet-500/40"
                  />
                </label>
              </div>
              <label className="block space-y-1 text-xs">
                <span className="font-medium text-slate-700 dark:text-slate-300">Working Directory (optional, e.g. project with components.json)</span>
                <input
                  type="text"
                  value={form.cwd}
                  onChange={(e) => setForm((f) => ({ ...f, cwd: e.target.value }))}
                  placeholder="Optional absolute directory path"
                  className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 px-3 py-2 text-sm font-mono text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-violet-500/40"
                />
              </label>
            </div>
          )}

          <div className="flex justify-end">
            <button
              type="submit"
              disabled={saving}
              className="inline-flex items-center gap-2 rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white shadow-soft hover:opacity-95 disabled:opacity-60 transition-opacity"
            >
              {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
              {saving ? 'Connecting...' : 'Add & Sync Tools'}
            </button>
          </div>
        </form>

        {/* Server List */}
        <section className="space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-slate-900 dark:text-white">
              Connected Servers ({servers.length})
            </h2>
          </div>

          {loading ? (
            <div className="flex items-center justify-center py-10 text-sm text-slate-500">
              <Loader2 className="mr-2 h-4 w-4 animate-spin text-violet-500" />
              Loading MCP servers...
            </div>
          ) : servers.length === 0 ? (
            <div className="rounded-3xl border border-dashed border-slate-300 dark:border-slate-700 p-10 text-center space-y-1">
              <Plug className="mx-auto h-6 w-6 text-slate-400" />
              <p className="text-sm font-medium text-slate-700 dark:text-slate-300">
                No MCP servers connected yet
              </p>
              <p className="text-xs text-slate-500 dark:text-slate-400">
                Add a Streamable HTTP MCP endpoint above, or click Load React Bits Preset for local stdio MCP.
              </p>
            </div>
          ) : (
            servers.map((srv) => {
              const isOpen = Boolean(expandedIds[srv.id]);
              return (
                <div
                  key={srv.id}
                  className="rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 overflow-hidden shadow-card"
                >
                  <div className="flex flex-wrap items-center justify-between gap-3 p-4">
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-semibold text-slate-900 dark:text-white">
                          {srv.name}
                        </span>
                        <span className="rounded-md bg-slate-100 dark:bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] uppercase text-slate-600 dark:text-slate-300">
                          {srv.transport}
                        </span>
                        <StatusBadge status={srv.last_status} />
                        <span className="inline-flex items-center gap-1 text-[11px] text-slate-500 dark:text-slate-400">
                          <Wrench className="h-3 w-3" />
                          {srv.tool_count} tool{srv.tool_count === 1 ? '' : 's'}
                        </span>
                      </div>
                      <p className="truncate font-mono text-[11px] text-slate-500 dark:text-slate-400">
                        {srv.transport === 'http'
                          ? srv.url
                          : `${srv.command} ${(srv.args || []).join(' ')}`}
                        {srv.has_auth && srv.auth_mask ? ` · auth: ${srv.auth_mask}` : ''}
                      </p>
                      {srv.last_error && (
                        <p className="text-[11px] text-rose-600 dark:text-rose-400">
                          {srv.last_error}
                        </p>
                      )}
                    </div>

                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => handleToggle(srv)}
                        className="rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800"
                      >
                        {srv.is_enabled ? 'Disable' : 'Enable'}
                      </button>
                      <button
                        type="button"
                        disabled={syncingId === srv.id}
                        onClick={() => handleSync(srv.id)}
                        className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800 disabled:opacity-50"
                      >
                        <RefreshCw className={`h-3 w-3 ${syncingId === srv.id ? 'animate-spin' : ''}`} />
                        Sync
                      </button>
                      <button
                        type="button"
                        onClick={() => handleDelete(srv.id)}
                        aria-label={`Delete ${srv.name}`}
                        className="rounded-lg p-1.5 text-slate-400 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/40"
                      >
                        <Trash2 className="h-4 w-4" />
                      </button>
                    </div>
                  </div>

                  {srv.tools?.length > 0 && (
                    <div className="border-t border-slate-100 dark:border-slate-800">
                      <button
                        type="button"
                        onClick={() => toggleExpand(srv.id)}
                        className="w-full flex items-center justify-between px-4 py-2 text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800/50"
                      >
                        <span>Discovered tools ({srv.tools.length})</span>
                        {isOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                      </button>
                      {isOpen && (
                        <ul className="divide-y divide-slate-100 dark:divide-slate-800 px-4 pb-3">
                          {srv.tools.map((t) => (
                            <li key={t.exposed_name || t.name} className="py-2 space-y-0.5">
                              <div className="flex flex-wrap items-center gap-2">
                                <span className="font-mono text-xs font-semibold text-violet-600 dark:text-violet-300">
                                  {t.exposed_name}
                                </span>
                                <span className="font-mono text-[10px] text-slate-400">
                                  ({t.name})
                                </span>
                              </div>
                              {t.description && (
                                <p className="text-[11px] text-slate-500 dark:text-slate-400">
                                  {t.description}
                                </p>
                              )}
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </section>
      </div>
    </div>
  );
}
