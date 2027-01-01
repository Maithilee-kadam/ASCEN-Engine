import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  CheckCircle2,
  ExternalLink,
  Eye,
  EyeOff,
  Info,
  KeyRound,
  Layers,
  Pencil,
  Plus,
  Power,
  RefreshCw,
  Trash2,
  X,
} from 'lucide-react';
import { api } from '../services/api';

const ALL_CAPABILITIES = [
  'chat',
  'reasoning',
  'code',
  'vision',
  'image_generation',
  'stt',
  'tts',
  'embedding',
  'rerank',
];

const ADD_KEY_PROVIDER_OPTIONS = [
  { value: 'gemini', label: 'Google Gemini' },
  { value: 'openai', label: 'OpenAI' },
  { value: 'openrouter', label: 'OpenRouter' },
  { value: 'huggingface', label: 'Hugging Face' },
  { value: 'cohere', label: 'Cohere' },
  { value: 'groq', label: 'Groq (Free Tier)' },
  { value: 'cerebras', label: 'Cerebras (Free Tier)' },
  { value: 'mistral', label: 'Mistral (Free Tier)' },
  { value: 'together', label: 'Together AI' },
  { value: 'fireworks', label: 'Fireworks AI' },
  { value: 'deepseek', label: 'DeepSeek' },
  { value: 'custom', label: 'Custom' },
];

function formatDate(iso) {
  if (!iso) return 'Never';
  try {
    return new Date(iso).toLocaleDateString();
  } catch {
    return iso;
  }
}

function formatTokens(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) {
    return 'Not available';
  }
  return Number(val).toLocaleString();
}

function formatCooldown(seconds) {
  if (!seconds || seconds <= 0) return '';
  if (seconds >= 3600) {
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    return m > 0 ? `resets in ~${h}h ${m}m` : `resets in ~${h}h`;
  }
  if (seconds >= 60) {
    return `resets in ~${Math.ceil(seconds / 60)}m`;
  }
  return `resets in ${Math.ceil(seconds)}s`;
}

export default function ApiKeysPage({ activeConversationId = null, liveTaskEvent = null }) {
  const [keys, setKeys] = useState([]);
  const [providers, setProviders] = useState([]);
  const [models, setModels] = useState([]);
  const [activeModel, setActiveModel] = useState(null);
  const [scopedConvId, setScopedConvId] = useState(null);
  const [activeCount, setActiveCount] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [registrationResult, setRegistrationResult] = useState(null);

  // Key modal state
  const [modalOpen, setModalOpen] = useState(false);
  const [editingKey, setEditingKey] = useState(null);
  const [label, setLabel] = useState('');
  const [provider, setProvider] = useState('gemini');
  const [fixedProvider, setFixedProvider] = useState(null); // slug when opened from a non-listed card
  const [customProviderName, setCustomProviderName] = useState('');
  const [apiKeyValue, setApiKeyValue] = useState('');
  const [keyCaps, setKeyCaps] = useState([]);
  const [isActive, setIsActive] = useState(true);
  const [showSecret, setShowSecret] = useState(false);
  const [saving, setSaving] = useState(false);

  // Add model modal
  const [modelModalOpen, setModelModalOpen] = useState(false);
  const [newModel, setNewModel] = useState({
    provider: '',
    model_id: '',
    capability: 'chat',
    tier: 'free',
    priority: 1,
    daily_limit: 100,
    timeout_seconds: 45,
  });

  const loadData = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const data = await api.listApiKeys(activeConversationId || undefined);
      setKeys(data.keys || []);
      setProviders(data.providers || []);
      setModels(data.models || []);
      setActiveModel(data.active_model || null);
      setScopedConvId(data.conversation_id || null);
      setActiveCount(data.active_count || 0);
    } catch (err) {
      setError(err.message || 'Could not load dynamic API configuration.');
    } finally {
      setLoading(false);
    }
  }, [activeConversationId]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  // Refresh live usage & active model when a chat task completes or fails over
  useEffect(() => {
    if (!liveTaskEvent) return;
    if (liveTaskEvent.event === 'task_completed' || liveTaskEvent.event === 'task_failed') {
      loadData();
    }
  }, [liveTaskEvent, loadData]);

  const openCreateModal = (defaultProvider) => {
    const allowedSlugs = new Set(ADD_KEY_PROVIDER_OPTIONS.map((o) => o.value));
    const requested = defaultProvider || 'gemini';
    const isListed = allowedSlugs.has(requested);
    const slug = requested;
    const meta = providers.find((p) => p.provider === slug);
    setEditingKey(null);
    setFixedProvider(isListed ? null : slug);
    setLabel('');
    setProvider(slug);
    setCustomProviderName('');
    setApiKeyValue('');
    setKeyCaps(meta?.capabilities ? [...meta.capabilities] : []);
    setIsActive(true);
    setShowSecret(false);
    setError('');
    setModalOpen(true);
  };

  const openEditModal = (entry) => {
    setEditingKey(entry);
    setFixedProvider(null);
    setLabel(entry.label);
    setProvider(entry.provider);
    setCustomProviderName('');
    setApiKeyValue('');
    setKeyCaps(entry.capabilities ? [...entry.capabilities] : []);
    setIsActive(entry.is_active);
    setShowSecret(false);
    setError('');
    setModalOpen(true);
  };

  const toggleCap = (cap, list, setter) => {
    setter(list.includes(cap) ? list.filter((c) => c !== cap) : [...list, cap]);
  };

  const handleSave = async (e) => {
    e.preventDefault();
    setSaving(true);
    setError('');
    setNotice('');
    try {
      if (editingKey) {
        const payload = {
          label: label.trim(),
          is_active: isActive,
          capabilities: keyCaps,
        };
        if (apiKeyValue.trim()) {
          payload.api_key = apiKeyValue.trim();
        }
        await api.updateApiKey(editingKey.id, payload);
        setNotice('API key updated and applied live.');
      } else {
        const isCustom = provider === 'custom';
        const trimmedCustomName = customProviderName.trim();
        if (isCustom && !trimmedCustomName) {
          setError('Provider Name is required for a custom provider.');
          setSaving(false);
          return;
        }
        const payload = {
          label: label.trim(),
          provider,
          api_key: apiKeyValue.trim(),
          capabilities: keyCaps,
          is_active: isActive,
        };
        if (isCustom) {
          payload.custom_provider_name = trimmedCustomName;
        }
        const created = await api.createApiKey(payload);
        const freshData = await api.listApiKeys(activeConversationId || undefined);
        const matchedProvider = (freshData?.providers || []).find(
          (p) => p.provider === created?.provider
        );
        setKeys(freshData.keys || []);
        setProviders(freshData.providers || []);
        setModels(freshData.models || []);
        setActiveModel(freshData.active_model || null);
        setScopedConvId(freshData.conversation_id || null);
        setActiveCount(freshData.active_count || 0);
        setRegistrationResult({
          provider: created?.provider || provider,
          displayName:
            created?.provider_display_name || matchedProvider?.display_name || provider,
          integrationStatus: created?.integration_status || 'connected',
          integrationMessage: created?.integration_message || '',
          discoveredModelsCount: created?.discovered_models_count || 0,
          capabilities: matchedProvider?.capabilities?.length
            ? matchedProvider.capabilities
            : created?.capabilities || [],
          isEnabled: matchedProvider ? Boolean(matchedProvider.is_enabled) : Boolean(created?.is_active),
        });
        setNotice('');
        setCustomProviderName('');
        setModalOpen(false);
        return;
      }
      setCustomProviderName('');
      setModalOpen(false);
      await loadData();
    } catch (err) {
      setError(err.message || 'Could not save API key.');
    } finally {
      setSaving(false);
    }
  };

  const handleToggleActive = async (entry) => {
    setError('');
    setNotice('');
    try {
      await api.updateApiKey(entry.id, { is_active: !entry.is_active });
      setNotice(!entry.is_active ? `${entry.label} activated.` : `${entry.label} deactivated.`);
      await loadData();
    } catch (err) {
      setError(err.message);
    }
  };

  const handleRevoke = async (entry) => {
    if (!window.confirm(`Revoke API key "${entry.label}"? This action cannot be undone.`)) {
      return;
    }
    setError('');
    setNotice('');
    try {
      await api.revokeApiKey(entry.id);
      setNotice(`${entry.label} revoked.`);
      await loadData();
    } catch (err) {
      setError(err.message);
    }
  };

  const handleToggleProvider = async (prov) => {
    setError('');
    try {
      await api.updateProvider(prov.provider, { is_enabled: !prov.is_enabled });
      setNotice(`${prov.display_name} ${prov.is_enabled ? 'disabled' : 'enabled'}.`);
      await loadData();
    } catch (err) {
      setError(err.message);
    }
  };

  const handleCreateModel = async (e) => {
    e.preventDefault();
    setSaving(true);
    setError('');
    try {
      await api.createModel({
        ...newModel,
        provider: newModel.provider || providers[0]?.provider || '',
        priority: Number(newModel.priority),
        daily_limit: Number(newModel.daily_limit),
        timeout_seconds: Number(newModel.timeout_seconds),
      });
      setNotice(`Model '${newModel.model_id}' added to Omni Router.`);
      setModelModalOpen(false);
      setNewModel({
        provider: providers[0]?.provider || '',
        model_id: '',
        capability: 'chat',
        tier: 'free',
        priority: 1,
        daily_limit: 100,
        timeout_seconds: 45,
      });
      await loadData();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  };

  const handleToggleModel = async (m) => {
    try {
      await api.updateModel(m.id, { is_enabled: !m.is_enabled });
      await loadData();
    } catch (err) {
      setError(err.message);
    }
  };

  const handleDeleteModel = async (m) => {
    try {
      await api.deleteModel(m.id);
      await loadData();
    } catch (err) {
      setError(err.message);
    }
  };

  const selectedProviderMeta = providers.find((p) => p.provider === provider);

  // Sort: Currently Using model first, then all other used models (highest tokens first),
  // then remaining unused models preserving capability + priority order.
  const sortedModels = useMemo(() => {
    const rank = (m) => {
      if (m.is_currently_using) return 0;
      if (typeof m.used_tokens === 'number' && m.used_tokens > 0) return 1;
      return 2;
    };
    return [...models].sort((a, b) => {
      const ra = rank(a);
      const rb = rank(b);
      if (ra !== rb) return ra - rb;
      if (ra === 1 && (b.used_tokens || 0) !== (a.used_tokens || 0)) {
        return (b.used_tokens || 0) - (a.used_tokens || 0);
      }
      const capCmp = String(a.capability || '').localeCompare(String(b.capability || ''));
      if (capCmp !== 0) return capCmp;
      return (a.priority || 0) - (b.priority || 0);
    });
  }, [models]);

  return (
    <div className="h-full overflow-y-auto px-4 py-8 sm:px-8">
      <div className="mx-auto max-w-6xl space-y-6">
        {/* Header */}
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
          <div>
            <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
              API keys
            </h1>
            <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
              Dynamically register providers, manage encrypted keys, and configure model routing without restarting.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <a
              href="/docs"
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3.5 py-2 text-xs font-semibold text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800"
            >
              <span>API Docs</span>
              <ExternalLink className="h-3.5 w-3.5" />
            </a>
            <button
              type="button"
              onClick={() => openCreateModal()}
              disabled={providers.length === 0}
              className="inline-flex items-center gap-1.5 rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white shadow-soft hover:opacity-95 disabled:opacity-50"
            >
              <Plus className="h-4 w-4" />
              Add New API Key
            </button>
          </div>
        </div>

        {/* Info Banner */}
        <div className="rounded-2xl border border-sky-200/80 dark:border-sky-800/50 bg-sky-50/70 dark:bg-sky-950/25 p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
          <div className="flex items-start gap-3">
            <Info className="h-5 w-5 text-sky-600 dark:text-sky-400 shrink-0 mt-0.5" />
            <div className="space-y-0.5 text-xs">
              <div className="font-semibold text-slate-900 dark:text-white">
                Dynamic Encrypted Key Vault ({activeCount} configured)
              </div>
              <p className="text-slate-600 dark:text-slate-300 leading-relaxed">
                Providers, keys, and models are discovered dynamically from SQLite. Keys are Fernet-encrypted at rest and never exposed in logs or responses. Environment variables act only as optional fallbacks.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={loadData}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-xl border border-sky-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3.5 py-2 text-xs font-semibold text-slate-700 dark:text-slate-200"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            Refresh
          </button>
        </div>

        {registrationResult && (
          <div
            data-testid="provider-registration-summary"
            className={`rounded-2xl border p-4 text-xs flex items-start justify-between gap-3 ${
              registrationResult.integrationStatus === 'requires_integration'
                ? 'border-amber-200 bg-amber-50/80 text-amber-900 dark:border-amber-800/60 dark:bg-amber-950/30 dark:text-amber-200'
                : 'border-emerald-200 bg-emerald-50/80 text-emerald-900 dark:border-emerald-800/60 dark:bg-emerald-950/30 dark:text-emerald-200'
            }`}
          >
            <div className="space-y-1.5">
              <div className="flex flex-wrap items-center gap-2 font-semibold">
                <CheckCircle2 className="h-4 w-4 shrink-0" />
                <span>{registrationResult.displayName}</span>
                <span className="rounded-full bg-white/80 dark:bg-slate-900/70 border border-current/20 px-2 py-0.5 text-[10px]">
                  {registrationResult.integrationStatus === 'requires_integration'
                    ? 'Integration Required'
                    : 'Connected'}
                </span>
                <span className="rounded-full bg-white/80 dark:bg-slate-900/70 border border-current/20 px-2 py-0.5 text-[10px]">
                  {registrationResult.isEnabled ? 'Enabled' : 'Disabled'}
                </span>
              </div>
              {registrationResult.integrationMessage && (
                <p className="opacity-90 leading-relaxed">{registrationResult.integrationMessage}</p>
              )}
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px]">
                <span>
                  Discovered models: <strong>{registrationResult.discoveredModelsCount}</strong>
                </span>
                <span>
                  Supported capabilities:{' '}
                  <strong>
                    {registrationResult.capabilities.length
                      ? registrationResult.capabilities.map((c) => c.replace('_', ' ')).join(', ')
                      : 'None verified'}
                  </strong>
                </span>
              </div>
            </div>
            <button
              type="button"
              onClick={() => setRegistrationResult(null)}
              aria-label="Dismiss registration summary"
              className="rounded-lg p-1 opacity-70 hover:opacity-100"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        )}

        {notice && (
          <div className="flex items-center gap-2 rounded-xl border border-emerald-200 bg-emerald-50 dark:bg-emerald-950/30 dark:border-emerald-800/60 px-4 py-3 text-xs text-emerald-700 dark:text-emerald-300">
            <CheckCircle2 className="h-4 w-4 shrink-0" />
            <span>{notice}</span>
          </div>
        )}

        {error && !modalOpen && !modelModalOpen && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 dark:bg-rose-950/30 dark:border-rose-800/60 px-4 py-3 text-xs text-rose-700 dark:text-rose-300">
            {error}
          </div>
        )}

        {/* Dynamic Provider Cards */}
        {providers.length > 0 && (
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3.5">
            {providers.map((p) => (
              <div
                key={p.provider}
                className={`rounded-2xl border bg-white dark:bg-slate-900 p-4 shadow-card flex flex-col justify-between gap-3 ${
                  p.is_enabled
                    ? 'border-slate-200/80 dark:border-slate-800'
                    : 'border-dashed border-slate-300 dark:border-slate-700 opacity-70'
                }`}
              >
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-sm font-semibold text-slate-900 dark:text-white truncate">
                      {p.display_name}
                    </span>
                    <span
                      className={`inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium ${
                        p.source === 'requires_integration'
                          ? 'bg-amber-50 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300'
                          : p.configured
                          ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300'
                          : 'bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400'
                      }`}
                    >
                      {p.source === 'requires_integration'
                        ? 'Integration Required'
                        : p.is_enabled
                        ? p.source
                        : 'disabled'}
                    </span>
                  </div>
                  <div className="flex flex-wrap gap-1">
                    {p.capabilities.slice(0, 3).map((cap) => (
                      <span
                        key={cap}
                        className="rounded-md bg-slate-100 dark:bg-slate-800 px-1.5 py-0.5 text-[10px] font-medium text-slate-600 dark:text-slate-300"
                      >
                        {cap.replace('_', ' ')}
                      </span>
                    ))}
                  </div>
                </div>
                <div className="flex items-center justify-between text-xs">
                  <button
                    type="button"
                    onClick={() => openCreateModal(p.provider)}
                    className="font-semibold text-blue-600 dark:text-violet-300 hover:underline"
                  >
                    {p.configured ? 'Rotate key' : 'Add key'}
                  </button>
                  <button
                    type="button"
                    onClick={() => handleToggleProvider(p)}
                    className="text-slate-400 hover:text-slate-700 dark:hover:text-slate-200"
                    title={p.is_enabled ? 'Disable provider' : 'Enable provider'}
                  >
                    <Power className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}

        {/* Your Keys Table */}
        <div className="rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-card overflow-hidden">
          <div className="px-5 py-4 border-b border-slate-100 dark:border-slate-800">
            <h2 className="text-base font-semibold text-slate-900 dark:text-white">Your keys</h2>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse">
              <thead>
                <tr className="border-b border-slate-100 dark:border-slate-800 text-xs font-medium text-slate-500 dark:text-slate-400">
                  <th className="px-5 py-3">Key Name</th>
                  <th className="px-5 py-3">API Key Token</th>
                  <th className="px-5 py-3">Permissions</th>
                  <th className="px-5 py-3">Created</th>
                  <th className="px-5 py-3">Last Used</th>
                  <th className="px-5 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800 text-sm">
                {loading ? (
                  <tr>
                    <td colSpan={6} className="px-5 py-10 text-center text-xs text-slate-400">
                      Loading keys...
                    </td>
                  </tr>
                ) : keys.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="px-5 py-10 text-center space-y-2">
                      <div className="mx-auto flex h-10 w-10 items-center justify-center rounded-xl ascen-gradient-soft text-violet-600 dark:text-violet-300">
                        <KeyRound className="h-5 w-5" />
                      </div>
                      <p className="text-xs text-slate-500 dark:text-slate-400">
                        No dynamic API keys added yet.
                      </p>
                    </td>
                  </tr>
                ) : (
                  keys.map((entry) => (
                    <tr
                      key={entry.id}
                      className="hover:bg-slate-50/70 dark:hover:bg-slate-800/35 transition-colors"
                    >
                      <td className="px-5 py-4">
                        <div className="font-semibold text-slate-900 dark:text-white text-sm">
                          {entry.label}
                        </div>
                        <div className="mt-0.5 flex items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
                          <span>{entry.provider_display_name}</span>
                          {!entry.is_active && (
                            <span className="rounded-full bg-slate-100 dark:bg-slate-800 px-2 py-0.5 text-[10px] font-medium text-slate-500">
                              Inactive
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="px-5 py-4">
                        <code
                          className={`font-mono text-xs ${
                            entry.is_active
                              ? 'text-emerald-600 dark:text-emerald-400'
                              : 'text-slate-400 line-through'
                          }`}
                        >
                          {entry.key_mask}
                        </code>
                      </td>
                      <td className="px-5 py-4">
                        <div className="flex flex-wrap gap-1">
                          {(entry.capabilities || []).map((cap) => (
                            <span
                              key={cap}
                              className="rounded-full bg-violet-50 dark:bg-violet-950/50 border border-violet-200/70 dark:border-violet-800/50 px-2 py-0.5 text-[10px] font-medium text-violet-700 dark:text-violet-300"
                            >
                              {cap.replace('_', ' ')}
                            </span>
                          ))}
                        </div>
                      </td>
                      <td className="px-5 py-4 text-xs text-slate-600 dark:text-slate-300 whitespace-nowrap">
                        {formatDate(entry.created_at)}
                      </td>
                      <td className="px-5 py-4 text-xs text-slate-500 dark:text-slate-400 whitespace-nowrap">
                        {formatDate(entry.last_used_at)}
                      </td>
                      <td className="px-5 py-4">
                        <div className="flex items-center justify-end gap-1.5">
                          <button
                            type="button"
                            onClick={() => openEditModal(entry)}
                            className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800"
                          >
                            <Pencil className="h-3 w-3" />
                            Edit
                          </button>
                          <button
                            type="button"
                            onClick={() => handleToggleActive(entry)}
                            className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1.5 text-xs font-medium text-blue-600 dark:text-sky-400 hover:bg-sky-50 dark:hover:bg-slate-800"
                          >
                            <Power className="h-3 w-3" />
                            {entry.is_active ? 'Disable' : 'Activate'}
                          </button>
                          <button
                            type="button"
                            onClick={() => handleRevoke(entry)}
                            className="inline-flex items-center gap-1 rounded-lg border border-rose-200 dark:border-rose-800/70 bg-rose-50/70 dark:bg-rose-950/30 px-2.5 py-1.5 text-xs font-medium text-rose-600 dark:text-rose-400 hover:bg-rose-100"
                          >
                            <Trash2 className="h-3 w-3" />
                            Revoke
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Dynamic Model Routing Table */}
        <div className="rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-card overflow-hidden">
          <div className="px-5 py-4 border-b border-slate-100 dark:border-slate-800 flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2.5">
              <Layers className="h-4 w-4 text-violet-600 dark:text-violet-300" />
              <h2 className="text-base font-semibold text-slate-900 dark:text-white">
                Dynamic model routing
              </h2>
              <span
                data-testid="routing-scope-badge"
                className={`rounded-full px-2.5 py-0.5 text-[10px] font-medium ${
                  activeModel
                    ? 'bg-[#111827] text-amber-300 border border-amber-500/40'
                    : 'bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400'
                }`}
              >
                {activeModel
                  ? `Active: ${activeModel.model_id}`
                  : scopedConvId
                  ? 'Active chat · 0 used yet'
                  : 'New Chat · 0 used'}
              </span>
            </div>
            <button
              type="button"
              onClick={() => {
                setNewModel((m) => ({ ...m, provider: providers[0]?.provider || '' }));
                setError('');
                setModelModalOpen(true);
              }}
              className="inline-flex items-center gap-1 rounded-xl border border-slate-200 dark:border-slate-700 px-3 py-1.5 text-xs font-semibold text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800"
            >
              <Plus className="h-3.5 w-3.5" />
              Add Model
            </button>
          </div>
          <div className="overflow-x-auto">
            <table data-testid="dynamic-model-routing-table" className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-100 dark:border-slate-800 text-slate-500 dark:text-slate-400 whitespace-nowrap">
                  <th className="px-4 py-2.5">Capability</th>
                  <th className="px-3 py-2.5">Priority</th>
                  <th className="px-3 py-2.5">Provider</th>
                  <th className="px-4 py-2.5">Model ID</th>
                  <th className="px-3 py-2.5">Status</th>
                  <th className="px-3 py-2.5">Tier</th>
                  <th className="px-3 py-2.5 text-right">Context Limit</th>
                  <th className="px-3 py-2.5 text-right">Used Tokens</th>
                  <th className="px-3 py-2.5 text-right">Remaining Tokens</th>
                  <th className="px-3 py-2.5 min-w-[120px]">Usage</th>
                  <th className="px-4 py-2.5 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                {sortedModels.map((m) => {
                  const isActive = Boolean(m.is_currently_using);
                  const availStatus = isActive ? 'using' : m.availability_status || 'unknown';
                  const availReason =
                    m.availability_reason ||
                    (availStatus === 'using'
                      ? 'Currently Using'
                      : availStatus === 'ready'
                      ? 'Ready'
                      : availStatus === 'unavailable'
                      ? 'Unavailable'
                      : 'Unknown');
                  const cooldownText = formatCooldown(m.cooldown_remaining_seconds);
                  const pct =
                    typeof m.usage_percent === 'number' && !Number.isNaN(m.usage_percent)
                      ? Math.max(0, Math.min(100, m.usage_percent))
                      : null;
                  const barColor =
                    pct === null
                      ? 'bg-slate-400'
                      : pct >= 90
                      ? 'bg-rose-500'
                      : pct >= 70
                      ? 'bg-amber-500'
                      : 'bg-emerald-400';

                  const rowCls =
                    availStatus === 'using'
                      ? 'bg-amber-950/90 text-amber-50 border-l-4 border-l-amber-400'
                      : availStatus === 'unavailable'
                      ? 'bg-rose-50/40 dark:bg-rose-950/15'
                      : '';

                  return (
                    <tr
                      key={m.id}
                      data-testid={`model-row-${m.provider}-${m.capability}`}
                      data-active-model={isActive ? 'true' : 'false'}
                      data-availability-status={availStatus}
                      className={rowCls}
                    >
                      <td className="px-4 py-2.5 font-medium whitespace-nowrap">{m.capability}</td>
                      <td className="px-3 py-2.5 font-mono">{m.priority}</td>
                      <td className="px-3 py-2.5 whitespace-nowrap">{m.provider}</td>
                      <td className="px-4 py-2.5 whitespace-nowrap">
                        <span className="font-mono">{m.model_id}</span>
                      </td>
                      <td className="px-3 py-2.5 whitespace-nowrap">
                        {availStatus === 'using' ? (
                          <span
                            data-testid="currently-using-badge"
                            className="inline-flex items-center gap-1.5 rounded-full bg-amber-500/20 border border-amber-400/50 px-2.5 py-0.5 text-[10px] font-semibold text-amber-300"
                          >
                            <span className="h-2 w-2 rounded-full bg-amber-400 shadow-[0_0_6px_rgba(251,191,36,0.85)]" />
                            Currently Using
                          </span>
                        ) : availStatus === 'ready' ? (
                          <span className="inline-flex items-center gap-1.5 rounded-full bg-emerald-50 dark:bg-emerald-950/40 border border-emerald-300/80 dark:border-emerald-600/50 px-2.5 py-0.5 text-[10px] font-semibold text-emerald-700 dark:text-emerald-300">
                            <span className="h-2 w-2 rounded-full bg-emerald-500" />
                            Ready
                          </span>
                        ) : availStatus === 'unavailable' ? (
                          <div className="space-y-0.5">
                            <span className="inline-flex items-center gap-1.5 rounded-full bg-rose-50 dark:bg-rose-950/50 border border-rose-200 dark:border-rose-700/60 px-2.5 py-0.5 text-[10px] font-semibold text-rose-700 dark:text-rose-300">
                              <span className="h-2 w-2 rounded-full bg-rose-500" />
                              {availReason}
                            </span>
                            {cooldownText && (
                              <div className="text-[10px] text-rose-600/90 dark:text-rose-400/90 pl-1">
                                {cooldownText}
                              </div>
                            )}
                          </div>
                        ) : (
                          <span className="inline-flex items-center gap-1.5 rounded-full bg-slate-100 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 px-2.5 py-0.5 text-[10px] font-medium text-slate-500 dark:text-slate-400">
                            <span className="h-2 w-2 rounded-full bg-slate-400" />
                            Unknown
                          </span>
                        )}
                      </td>
                      <td className="px-3 py-2.5">
                        <span
                          className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                            m.tier === 'free'
                              ? isActive
                                ? 'bg-emerald-500/20 text-emerald-300'
                                : 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300'
                              : 'bg-amber-50 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300'
                          }`}
                        >
                          {m.tier}
                        </span>
                      </td>
                      <td className="px-3 py-2.5 text-right font-mono whitespace-nowrap">
                        {formatTokens(m.context_limit)}
                      </td>
                      <td className="px-3 py-2.5 text-right font-mono whitespace-nowrap">
                        {formatTokens(m.used_tokens)}
                      </td>
                      <td
                        className={`px-3 py-2.5 text-right font-mono whitespace-nowrap ${
                          isActive
                            ? 'text-emerald-400 font-semibold'
                            : 'text-emerald-600 dark:text-emerald-400'
                        }`}
                      >
                        {formatTokens(m.remaining_tokens)}
                      </td>
                      <td className="px-3 py-2.5 whitespace-nowrap">
                        {pct !== null ? (
                          <div className="space-y-1">
                            <div
                              className={`h-1.5 w-full overflow-hidden rounded-full ${
                                isActive ? 'bg-slate-700' : 'bg-slate-200 dark:bg-slate-800'
                              }`}
                            >
                              <div
                                className={`h-full rounded-full transition-all ${barColor}`}
                                style={{ width: `${pct > 0 && pct < 2 ? 2 : pct}%` }}
                              />
                            </div>
                            <div
                              className={`text-[10px] font-mono ${
                                isActive ? 'text-slate-300' : 'text-slate-500 dark:text-slate-400'
                              }`}
                            >
                              {pct < 0.01 && pct > 0 ? '<0.01%' : `${pct.toFixed(2)}%`}
                            </div>
                          </div>
                        ) : (
                          <span className={isActive ? 'text-slate-400 text-[10px]' : 'text-slate-400 text-[10px]'}>
                            Not available
                          </span>
                        )}
                      </td>
                      <td className="px-4 py-2.5 text-right whitespace-nowrap space-x-1.5">
                        <button
                          type="button"
                          onClick={() => handleToggleModel(m)}
                          className={`rounded-lg border px-2 py-1 text-[11px] ${
                            isActive
                              ? 'border-slate-600 text-slate-200 hover:bg-slate-800'
                              : 'border-slate-200 dark:border-slate-700'
                          }`}
                        >
                          {m.is_enabled ? 'Disable' : 'Enable'}
                        </button>
                        <button
                          type="button"
                          onClick={() => handleDeleteModel(m)}
                          className={`rounded-lg border px-2 py-1 text-[11px] ${
                            isActive
                              ? 'border-rose-500/50 text-rose-300 hover:bg-rose-950/40'
                              : 'border-rose-200 dark:border-rose-800/70 text-rose-600 dark:text-rose-400'
                          }`}
                        >
                          Delete
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      {/* Add / Edit Key Modal */}
      {modalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <div className="fixed inset-0 bg-slate-900/50 backdrop-blur-sm" onClick={() => setModalOpen(false)} />
          <div className="relative z-10 w-full max-w-md rounded-3xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-6 shadow-2xl">
            <div className="flex items-center justify-between mb-4">
              <h3 className="text-lg font-bold text-slate-900 dark:text-white">
                {editingKey ? 'Update API Key' : 'Add New API Key'}
              </h3>
              <button type="button" onClick={() => setModalOpen(false)} className="rounded-lg p-1 text-slate-400 hover:bg-slate-100">
                <X className="h-5 w-5" />
              </button>
            </div>
            <form onSubmit={handleSave} className="space-y-4">
              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">Key Name</label>
                <input
                  type="text"
                  required
                  minLength={2}
                  value={label}
                  onChange={(e) => setLabel(e.target.value)}
                  placeholder="e.g., Primary Provider Key"
                  className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2 text-sm focus:outline-none focus:border-blue-400"
                />
              </div>
              <div>
                <label htmlFor="api-key-provider" className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">Provider</label>
                <select
                  id="api-key-provider"
                  value={provider}
                  disabled={Boolean(editingKey || fixedProvider)}
                  onChange={(e) => {
                    const nextSlug = e.target.value;
                    setProvider(nextSlug);
                    if (nextSlug !== 'custom') {
                      setCustomProviderName('');
                      const meta = providers.find((p) => p.provider === nextSlug);
                      setKeyCaps(meta?.capabilities ? [...meta.capabilities] : []);
                    } else {
                      setKeyCaps(['chat']);
                    }
                  }}
                  className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2 text-sm disabled:opacity-60"
                >
                  {editingKey ? (
                    <option value={editingKey.provider}>
                      {editingKey.provider_display_name || editingKey.provider}
                    </option>
                  ) : fixedProvider ? (
                    <option value={fixedProvider}>
                      {selectedProviderMeta?.display_name || fixedProvider}
                    </option>
                  ) : (
                    ADD_KEY_PROVIDER_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))
                  )}
                </select>
              </div>
              {!editingKey && provider === 'custom' && (
                <div>
                  <label htmlFor="api-key-custom-provider-name" className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">
                    Provider Name
                  </label>
                  <input
                    id="api-key-custom-provider-name"
                    type="text"
                    required
                    minLength={2}
                    maxLength={120}
                    value={customProviderName}
                    onChange={(e) => setCustomProviderName(e.target.value)}
                    placeholder="e.g., Groq"
                    className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2 text-sm focus:outline-none focus:border-blue-400"
                  />
                </div>
              )}
              <div>
                <div className="flex items-center justify-between mb-1">
                  <label className="text-xs font-medium text-slate-700 dark:text-slate-300">
                    API Key {editingKey && '(leave blank to keep current)'}
                  </label>
                  {selectedProviderMeta?.docs_url && (
                    <a href={selectedProviderMeta.docs_url} target="_blank" rel="noreferrer" className="text-[11px] text-blue-600 dark:text-violet-300 hover:underline">
                      Get key
                    </a>
                  )}
                </div>
                <div className="relative">
                  <input
                    type={showSecret ? 'text' : 'password'}
                    required={!editingKey}
                    minLength={editingKey ? 0 : 8}
                    value={apiKeyValue}
                    onChange={(e) => setApiKeyValue(e.target.value)}
                    placeholder={selectedProviderMeta?.placeholder || 'Paste API key...'}
                    className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 pl-3.5 pr-10 py-2 text-sm font-mono focus:outline-none focus:border-blue-400"
                  />
                  <button
                    type="button"
                    onClick={() => setShowSecret((v) => !v)}
                    className="absolute right-2.5 top-1/2 -translate-y-1/2 text-slate-400"
                  >
                    {showSecret ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                  </button>
                </div>
              </div>
              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">Permitted Capabilities</label>
                <div className="flex flex-wrap gap-1.5">
                  {ALL_CAPABILITIES.map((cap) => {
                    const isCustom = !editingKey && provider === 'custom';
                    const supportedSet = new Set(selectedProviderMeta?.capabilities || []);
                    const unsupported = !isCustom && selectedProviderMeta ? !supportedSet.has(cap) : false;
                    return (
                      <button
                        key={cap}
                        type="button"
                        disabled={unsupported}
                        title={
                          unsupported
                            ? `${selectedProviderMeta?.display_name || provider} does not support ${cap.replace('_', ' ')}`
                            : isCustom
                            ? 'Verified automatically against discovered models and adapter capabilities'
                            : undefined
                        }
                        onClick={() => toggleCap(cap, keyCaps, setKeyCaps)}
                        className={`rounded-full px-2.5 py-1 text-[11px] font-medium border ${
                          unsupported
                            ? 'bg-slate-50 border-slate-200 text-slate-300 dark:bg-slate-900 dark:border-slate-800 dark:text-slate-600 cursor-not-allowed'
                            : keyCaps.includes(cap)
                            ? 'bg-violet-100 border-violet-300 text-violet-800 dark:bg-violet-950/60 dark:border-violet-600 dark:text-violet-200'
                            : 'bg-white border-slate-200 text-slate-500 dark:bg-slate-950 dark:border-slate-700'
                        }`}
                      >
                        {cap.replace('_', ' ')}
                      </button>
                    );
                  })}
                </div>
                {!editingKey && provider === 'custom' && (
                  <p className="mt-1.5 text-[11px] text-slate-500 dark:text-slate-400">
                    Supported providers are verified automatically via their API and restricted to discovered capabilities. Unrecognized providers are stored encrypted with status <strong>Integration Required</strong>.
                  </p>
                )}
              </div>
              <label className="inline-flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer">
                <input type="checkbox" checked={isActive} onChange={(e) => setIsActive(e.target.checked)} className="rounded border-slate-300" />
                Set active immediately for this provider
              </label>
              {error && <div className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">{error}</div>}
              <div className="flex justify-end gap-2 pt-1">
                <button type="button" onClick={() => setModalOpen(false)} className="rounded-xl border border-slate-200 px-4 py-2 text-xs font-medium">Cancel</button>
                <button type="submit" disabled={saving} className="rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white disabled:opacity-50">
                  {saving ? 'Saving...' : editingKey ? 'Save Changes' : 'Add API Key'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* Add Model Modal */}
      {modelModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <div className="fixed inset-0 bg-slate-900/50 backdrop-blur-sm" onClick={() => setModelModalOpen(false)} />
          <div className="relative z-10 w-full max-w-md rounded-3xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-6 shadow-2xl">
            <div className="flex items-center justify-between mb-4">
              <h3 className="text-lg font-bold text-slate-900 dark:text-white">Add Model Configuration</h3>
              <button type="button" onClick={() => setModelModalOpen(false)} className="rounded-lg p-1 text-slate-400"><X className="h-5 w-5" /></button>
            </div>
            <form onSubmit={handleCreateModel} className="space-y-3.5 text-xs">
              <select value={newModel.provider} onChange={(e) => setNewModel({ ...newModel, provider: e.target.value })} className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-sm">
                {providers.map((p) => (<option key={p.provider} value={p.provider}>{p.display_name}</option>))}
              </select>
              <input required value={newModel.model_id} onChange={(e) => setNewModel({ ...newModel, model_id: e.target.value })} placeholder="Model ID (e.g., llama-3.3-70b-versatile)" className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-sm font-mono" />
              <div className="grid grid-cols-2 gap-2.5">
                <select value={newModel.capability} onChange={(e) => setNewModel({ ...newModel, capability: e.target.value })} className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-sm">
                  {ALL_CAPABILITIES.map((c) => (<option key={c} value={c}>{c}</option>))}
                </select>
                <select value={newModel.tier} onChange={(e) => setNewModel({ ...newModel, tier: e.target.value })} className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-sm">
                  <option value="free">free</option>
                  <option value="paid">paid</option>
                </select>
              </div>
              <div className="grid grid-cols-3 gap-2">
                <input type="number" min={1} max={100} value={newModel.priority} onChange={(e) => setNewModel({ ...newModel, priority: e.target.value })} placeholder="Priority" className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-sm" />
                <input type="number" min={1} value={newModel.daily_limit} onChange={(e) => setNewModel({ ...newModel, daily_limit: e.target.value })} placeholder="Daily limit" className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-sm" />
                <input type="number" min={5} max={180} value={newModel.timeout_seconds} onChange={(e) => setNewModel({ ...newModel, timeout_seconds: e.target.value })} placeholder="Timeout s" className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-sm" />
              </div>
              {error && <div className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">{error}</div>}
              <div className="flex justify-end gap-2 pt-1">
                <button type="button" onClick={() => setModelModalOpen(false)} className="rounded-xl border border-slate-200 px-4 py-2">Cancel</button>
                <button type="submit" disabled={saving} className="rounded-xl ascen-gradient px-4 py-2 font-semibold text-white">Add Model</button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
