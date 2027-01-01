import { createWorkspaceApi } from './workspaceApi';
import {
  createRequestId,
  logApiError,
  logApiRequest,
  logApiResponse,
} from '../utils/networkLogger';

const API_BASE = import.meta.env.VITE_API_BASE_URL || '/api/v1';
const TOKEN_KEY = 'ascen_access_token';
const REFRESH_TOKEN_KEY = 'ascen_refresh_token';

const NO_REFRESH_PATHS = new Set([
  '/auth/login',
  '/auth/register',
  '/auth/refresh',
  '/auth/logout',
]);

let refreshPromise = null;
let sessionExpiredHandler = null;

export function onSessionExpired(handler) {
  sessionExpiredHandler = handler;
  return () => {
    if (sessionExpiredHandler === handler) {
      sessionExpiredHandler = null;
    }
  };
}

export function getStoredToken() {
  return localStorage.getItem(TOKEN_KEY);
}

export function setStoredToken(token) {
  if (token) {
    localStorage.setItem(TOKEN_KEY, token);
  } else {
    localStorage.removeItem(TOKEN_KEY);
  }
}

export function getStoredRefreshToken() {
  return localStorage.getItem(REFRESH_TOKEN_KEY);
}

export function setStoredRefreshToken(token) {
  if (token) {
    localStorage.setItem(REFRESH_TOKEN_KEY, token);
  } else {
    localStorage.removeItem(REFRESH_TOKEN_KEY);
  }
}

export function setAuthTokens(accessToken, refreshToken) {
  setStoredToken(accessToken);
  if (refreshToken !== undefined) {
    setStoredRefreshToken(refreshToken);
  }
}

export function clearStoredTokens() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(REFRESH_TOKEN_KEY);
}

function notifySessionExpired(message = 'Your session has expired. Please sign in again.') {
  clearStoredTokens();
  window.dispatchEvent(new CustomEvent('ascen:session-expired', { detail: { message } }));
  if (sessionExpiredHandler) {
    sessionExpiredHandler(message);
  }
}

/**
 * Refreshes the expired access token using the stored refresh token.
 * Single-flight: simultaneous 401 requests share ONE /auth/refresh call.
 * Returns the new access token string, or null if refresh failed.
 */
export async function refreshAccessToken() {
  if (refreshPromise) return refreshPromise;

  const refreshToken = getStoredRefreshToken();
  if (!refreshToken) {
    notifySessionExpired();
    return null;
  }

  refreshPromise = (async () => {
    const requestId = createRequestId();
    const url = `${API_BASE}/auth/refresh`;
    const startedAt = performance.now();
    logApiRequest({ requestId, method: 'POST', url, body: { refresh_token: refreshToken } });
    try {
      const res = await fetch(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Request-ID': requestId,
        },
        body: JSON.stringify({ refresh_token: refreshToken }),
      });
      const durationMs = Math.round(performance.now() - startedAt);
      const serverRequestId = res.headers.get('x-request-id');
      if (!res.ok) {
        logApiResponse({ requestId, serverRequestId, method: 'POST', url, status: res.status, durationMs });
        notifySessionExpired();
        return null;
      }
      const data = await res.json();
      logApiResponse({ requestId, serverRequestId, method: 'POST', url, status: res.status, durationMs, data });
      if (!data?.access_token) {
        notifySessionExpired();
        return null;
      }
      setAuthTokens(data.access_token, data.refresh_token ?? refreshToken);
      window.dispatchEvent(
        new CustomEvent('ascen:token-refreshed', { detail: { token: data.access_token } })
      );
      return data.access_token;
    } catch (err) {
      logApiError({
        requestId,
        method: 'POST',
        url,
        durationMs: Math.round(performance.now() - startedAt),
        error: err,
      });
      // Transient network failure should not wipe valid tokens unexpectedly
      return null;
    } finally {
      refreshPromise = null;
    }
  })();

  return refreshPromise;
}

export function buildFileUrl(relativeUrl) {
  const token = getStoredToken();
  if (!relativeUrl) return '';
  const sep = relativeUrl.includes('?') ? '&' : '?';
  return token ? `${relativeUrl}${sep}token=${encodeURIComponent(token)}` : relativeUrl;
}

async function request(path, options = {}, _retried = false) {
  const token = getStoredToken();
  const requestId = createRequestId();
  const method = (options.method || 'GET').toUpperCase();
  const url = `${API_BASE}${path}`;
  const headers = { ...(options.headers || {}), 'X-Request-ID': requestId };

  if (token && !headers.Authorization) {
    headers.Authorization = `Bearer ${token}`;
  }
  if (!(options.body instanceof FormData) && options.body && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }

  const startedAt = performance.now();
  logApiRequest({ requestId, method, url, body: options.body });

  let res;
  try {
    res = await fetch(url, {
      ...options,
      headers,
      body:
        options.body instanceof FormData || typeof options.body === 'string'
          ? options.body
          : options.body
          ? JSON.stringify(options.body)
          : undefined,
    });
  } catch (err) {
    logApiError({
      requestId,
      method,
      url,
      durationMs: Math.round(performance.now() - startedAt),
      error: err,
    });
    if (err?.name === 'AbortError') throw err;
    throw new Error('Cannot reach the server. Please make sure the backend is running.');
  }

  const durationMs = Math.round(performance.now() - startedAt);
  const serverRequestId = res.headers.get('x-request-id');

  // Single-flight transparent refresh on 401 (never loops; skips auth endpoints)
  if (res.status === 401 && !_retried && !NO_REFRESH_PATHS.has(path)) {
    logApiResponse({
      requestId,
      serverRequestId,
      method,
      url,
      status: res.status,
      durationMs,
      retried: false,
    });
    const newToken = await refreshAccessToken();
    if (newToken) {
      if (options.signal?.aborted) {
        const abortErr = new Error('The operation was aborted.');
        abortErr.name = 'AbortError';
        throw abortErr;
      }
      const retryHeaders = { ...(options.headers || {}), Authorization: `Bearer ${newToken}` };
      return request(path, { ...options, headers: retryHeaders }, true);
    }
  }

  if (res.status === 204) {
    logApiResponse({
      requestId,
      serverRequestId,
      method,
      url,
      status: res.status,
      durationMs,
      retried: _retried,
    });
    return null;
  }

  let data = null;
  const contentType = res.headers.get('content-type') || '';
  if (contentType.includes('application/json')) {
    data = await res.json();
  }

  logApiResponse({
    requestId,
    serverRequestId,
    method,
    url,
    status: res.status,
    durationMs,
    data,
    retried: _retried,
  });

  if (!res.ok) {
    const msg =
      (data && (data.message || data.detail)) ||
      (res.status === 401
        ? 'Your session has expired. Please sign in again.'
        : 'Something went wrong. Please try again.');
    const error = new Error(msg);
    error.status = res.status;
    error.code = data?.error || 'request_failed';
    throw error;
  }

  return data;
}

async function streamSsePost(url, payload, { signal, onEvent } = {}) {
  const makeHeaders = () => {
    const headers = {
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
      'X-Request-ID': createRequestId(),
    };
    const token = getStoredToken();
    if (token) headers.Authorization = `Bearer ${token}`;
    return headers;
  };

  let res = await fetch(url, {
    method: 'POST',
    headers: makeHeaders(),
    body: JSON.stringify(payload),
    signal,
  });
  if (res.status === 401) {
    const refreshed = await refreshAccessToken();
    if (refreshed) {
      res = await fetch(url, {
        method: 'POST',
        headers: makeHeaders(),
        body: JSON.stringify(payload),
        signal,
      });
    }
  }
  const contentType = (res.headers.get('content-type') || '').toLowerCase();
  if (!res.ok || !contentType.includes('text/event-stream') || !res.body) {
    let serverMsg = '';
    if (contentType.includes('application/json')) {
      try {
        const errBody = await res.json();
        serverMsg = errBody?.message || errBody?.detail || '';
      } catch {
        serverMsg = '';
      }
    }
    const err = new Error(serverMsg || `Streaming unavailable (HTTP ${res.status}).`);
    err.status = res.status;
    err.canFallback =
      res.status === 404 ||
      res.status === 405 ||
      res.status === 501 ||
      (res.ok && !contentType.includes('text/event-stream'));
    throw err;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let lastDone = null;
  let sawError = false;

  const dispatchBlock = (rawBlock) => {
    const block = rawBlock.trim();
    if (!block) return;
    let eventName = 'message';
    const dataLines = [];
    for (const line of block.split(/\r?\n/)) {
      if (line.startsWith('event:')) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trim());
      }
    }
    if (!dataLines.length) return;
    let parsed = null;
    try {
      parsed = JSON.parse(dataLines.join('\n'));
    } catch {
      return;
    }
    if (eventName === 'done') lastDone = parsed;
    if (eventName === 'error') sawError = true;
    if (typeof onEvent === 'function') {
      onEvent(eventName, parsed);
    }
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split(/\r?\n\r?\n/);
      buffer = parts.pop() || '';
      for (const p of parts) dispatchBlock(p);
    }
    if (buffer.trim()) dispatchBlock(buffer);
  } finally {
    reader.releaseLock();
  }
  return { done: lastDone, hadError: sawError };
}

export const api = {
  // Health
  health: () => request('/health'),

  // Auth
  register: (payload) => request('/auth/register', { method: 'POST', body: payload }),
  login: (payload) => request('/auth/login', { method: 'POST', body: payload }),
  refresh: (refreshToken) =>
    request('/auth/refresh', { method: 'POST', body: { refresh_token: refreshToken } }),
  logout: (refreshToken) =>
    request('/auth/logout', { method: 'POST', body: { refresh_token: refreshToken || null } }),
  me: () => request('/auth/me'),
  updateProfile: (payload) => request('/auth/me', { method: 'PATCH', body: payload }),
  changePassword: (payload) =>
    request('/auth/change-password', { method: 'POST', body: payload }),

  // Settings (safe workspace readiness only)
  workspaceStatus: () => request('/settings/status'),

  // Dynamic Provider API Keys, Providers & Model Registry
  listApiKeys: (conversationId) =>
    request(
      `/api-keys${conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : ''}`
    ),
  createApiKey: (payload) => request('/api-keys', { method: 'POST', body: payload }),
  updateApiKey: (id, payload) =>
    request(`/api-keys/${id}`, { method: 'PATCH', body: payload }),
  revokeApiKey: (id) => request(`/api-keys/${id}`, { method: 'DELETE' }),
  registerProvider: (payload) =>
    request('/api-keys/providers', { method: 'POST', body: payload }),
  updateProvider: (slug, payload) =>
    request(`/api-keys/providers/${slug}`, { method: 'PATCH', body: payload }),
  listModels: (capability, conversationId) => {
    const qs = new URLSearchParams();
    if (capability) qs.set('capability', capability);
    if (conversationId) qs.set('conversation_id', conversationId);
    const q = qs.toString();
    return request(`/api-keys/models${q ? `?${q}` : ''}`);
  },
  createModel: (payload) =>
    request('/api-keys/models', { method: 'POST', body: payload }),
  updateModel: (id, payload) =>
    request(`/api-keys/models/${id}`, { method: 'PATCH', body: payload }),
  deleteModel: (id) => request(`/api-keys/models/${id}`, { method: 'DELETE' }),

  // External MCP (Model Context Protocol) Servers
  listMcpServers: () => request('/mcp/servers'),
  listMcpTools: () => request('/mcp/tools'),
  createMcpServer: (payload) =>
    request('/mcp/servers', { method: 'POST', body: payload }),
  updateMcpServer: (id, payload) =>
    request(`/mcp/servers/${id}`, { method: 'PATCH', body: payload }),
  syncMcpServer: (id) =>
    request(`/mcp/servers/${id}/sync`, { method: 'POST' }),
  deleteMcpServer: (id) =>
    request(`/mcp/servers/${id}`, { method: 'DELETE' }),

  // Autonomous Agent Goals
  listAgentTools: () => request('/agent/tools'),
  sandboxStatus: () => request('/agent/sandbox/status'),
  previewBlueprint: (prompt) =>
    request('/agent/blueprint-preview', { method: 'POST', body: { prompt } }),
  runGoal: (payload) => request('/agent/goals', { method: 'POST', body: payload }),
  getGoal: (id) => request(`/agent/goals/${id}`),
  verifyGoal: (id, payload = {}) =>
    request(`/agent/goals/${id}/verify`, { method: 'POST', body: payload }),
  resumeGoal: (id) => request(`/agent/goals/${id}/resume`, { method: 'POST' }),
  cancelGoal: (id) => request(`/agent/goals/${id}/cancel`, { method: 'POST' }),

  // Conversations & Chat
  listConversations: () => request('/conversations'),
  createConversation: (payload) =>
    request('/conversations', { method: 'POST', body: payload }),
  getConversation: (id) => request(`/conversations/${id}`),
  conversationStatus: (id) => request(`/conversations/${id}/status`),
  renameConversation: (id, title) =>
    request(`/conversations/${id}`, { method: 'PATCH', body: { title } }),
  deleteConversation: (id) =>
    request(`/conversations/${id}`, { method: 'DELETE' }),
  sendMessage: (conversationId, payload, signal) =>
    request(`/conversations/${conversationId}/messages`, {
      method: 'POST',
      body: payload,
      signal,
    }),
  streamMessage: async (conversationId, payload, { signal, onEvent } = {}) =>
    streamSsePost(`${API_BASE}/conversations/${conversationId}/messages/stream`, payload, {
      signal,
      onEvent,
    }),
  editMessage: (conversationId, messageId, payload, signal) =>
    request(`/conversations/${conversationId}/messages/${messageId}/edit`, {
      method: 'POST',
      body: payload,
      signal,
    }),
  streamEditMessage: async (conversationId, messageId, payload, { signal, onEvent } = {}) =>
    streamSsePost(
      `${API_BASE}/conversations/${conversationId}/messages/${messageId}/edit/stream`,
      payload,
      { signal, onEvent }
    ),
  listMessageVersions: (conversationId, messageId) =>
    request(`/conversations/${conversationId}/messages/${messageId}/versions`),
  activateMessageVersion: (conversationId, messageId) =>
    request(`/conversations/${conversationId}/messages/${messageId}/activate`, {
      method: 'POST',
    }),

  // Universal Multi-Language Code Execution
  listCodeLanguages: () => request('/code-execution/languages'),
  runCode: (payload) =>
    request('/code-execution/run', { method: 'POST', body: payload }),
  streamRunCode: async (payload, { signal, onEvent } = {}) =>
    streamSsePost(`${API_BASE}/code-execution/run/stream`, payload, {
      signal,
      onEvent,
    }),
  sendCodeStdin: (executionId, input) =>
    request(`/code-execution/${executionId}/stdin`, {
      method: 'POST',
      body: { input: input ?? '' },
    }),
  listCodeExecutionHistory: (conversationId, limit = 30) => {
    const qs = new URLSearchParams();
    if (conversationId) qs.set('conversation_id', conversationId);
    qs.set('limit', String(limit));
    return request(`/code-execution/history?${qs.toString()}`);
  },
  cancelCodeExecution: (executionId) =>
    request(`/code-execution/${executionId}/cancel`, { method: 'POST' }),

  // Tasks
  listTasks: (params = {}) => {
    const qs = new URLSearchParams();
    if (params.status_filter) qs.set('status_filter', params.status_filter);
    if (params.include_subtasks) qs.set('include_subtasks', 'true');
    const query = qs.toString();
    return request(`/tasks${query ? `?${query}` : ''}`);
  },
  createTask: (payload) => request('/tasks', { method: 'POST', body: payload }),
  getTask: (id) => request(`/tasks/${id}`),
  runTask: (id) => request(`/tasks/${id}/run`, { method: 'POST' }),
  planTask: (payload) => request('/tasks/plan', { method: 'POST', body: payload }),
  resumeTask: (id) => request(`/tasks/${id}/resume`, { method: 'POST' }),
  approveTask: (id) => request(`/tasks/${id}/approve`, { method: 'POST' }),
  cancelTask: (id) => request(`/tasks/${id}/cancel`, { method: 'POST' }),
  deleteTask: (id) => request(`/tasks/${id}`, { method: 'DELETE' }),

  // Documents & Research (Phase 6)
  listDocuments: () => request('/documents'),
  getDocumentInfo: (fileId) => request(`/documents/${fileId}/info`),
  summarizeDocument: (fileId, payload = {}) =>
    request(`/documents/${fileId}/summarize`, { method: 'POST', body: payload }),
  askDocuments: (payload) =>
    request('/documents/ask', { method: 'POST', body: payload }),
  compareDocuments: (payload) =>
    request('/documents/compare', { method: 'POST', body: payload }),
  extractDocumentStructure: (fileId, payload = {}) =>
    request(`/documents/${fileId}/extract`, { method: 'POST', body: payload }),

  // Data Analysis (Phase 7)
  listDatasets: () => request('/data/datasets'),
  profileDataset: (fileId) => request(`/data/${fileId}/profile`, { method: 'POST' }),
  queryDataset: (fileId, payload) =>
    request(`/data/${fileId}/query`, { method: 'POST', body: payload }),
  cleanDatasetPreview: (fileId, payload = {}) =>
    request(`/data/${fileId}/clean`, { method: 'POST', body: payload }),
  chartDataset: (fileId, payload) =>
    request(`/data/${fileId}/chart`, { method: 'POST', body: payload }),
  compareDatasets: (fileIdA, fileIdB) =>
    request('/data/compare', { method: 'POST', body: { file_id_a: fileIdA, file_id_b: fileIdB } }),
  askDataset: (fileId, question) =>
    request(`/data/${fileId}/ask`, { method: 'POST', body: { question } }),

  // Files
  uploadFile: (file) => {
    const form = new FormData();
    form.append('file', file);
    return request('/files/upload', { method: 'POST', body: form });
  },
  listFiles: () => request('/files'),
  listConversationFiles: (conversationId) =>
    request(`/files/conversation/${encodeURIComponent(conversationId)}`),
  getFileMetadata: (fileId) =>
    request(`/files/${encodeURIComponent(fileId)}`),
  previewFile: (fileId, { signal } = {}) =>
    request(`/files/${encodeURIComponent(fileId)}/preview`, { signal }),
  generateFiles: (payload) =>
    request('/files/generate', { method: 'POST', body: payload }),
  packageConversationZip: (conversationId, filename = 'conversation_files.zip') =>
    request(
      `/files/conversation/${encodeURIComponent(conversationId)}/zip?filename=${encodeURIComponent(filename)}`,
      { method: 'POST' }
    ),
  fetchFileBlob: async (downloadUrl, options = {}, _retried = false) => {
    const signal =
      options && typeof options === 'object' ? options.signal : undefined;
    const isRetried = typeof options === 'boolean' ? options : _retried;
    const token = getStoredToken();
    const requestId = createRequestId();
    const headers = { 'X-Request-ID': requestId };
    if (token) headers.Authorization = `Bearer ${token}`;

    const fullUrl = downloadUrl.includes('download=')
      ? downloadUrl
      : `${downloadUrl}${downloadUrl.includes('?') ? '&' : '?'}download=1`;

    const startedAt = performance.now();
    logApiRequest({ requestId, method: 'GET', url: fullUrl });

    let res;
    try {
      res = await fetch(fullUrl, { method: 'GET', headers, signal });
    } catch (err) {
      logApiError({
        requestId,
        method: 'GET',
        url: fullUrl,
        durationMs: Math.round(performance.now() - startedAt),
        error: err,
      });
      if (err?.name === 'AbortError') throw err;
      throw new Error('Cannot reach the server to load this file.');
    }

    const durationMs = Math.round(performance.now() - startedAt);
    const serverRequestId = res.headers.get('x-request-id');
    logApiResponse({
      requestId,
      serverRequestId,
      method: 'GET',
      url: fullUrl,
      status: res.status,
      durationMs,
      retried: isRetried,
    });

    if (res.status === 401 && !isRetried) {
      const newToken = await refreshAccessToken();
      if (newToken) {
        if (signal?.aborted) {
          const abortErr = new Error('The operation was aborted.');
          abortErr.name = 'AbortError';
          throw abortErr;
        }
        return api.fetchFileBlob(downloadUrl, { signal }, true);
      }
    }

    if (!res.ok) {
      let msg =
        res.status === 401
          ? 'Your session has expired. Please sign in again.'
          : res.status === 404
          ? 'This file is no longer available or you do not have access to it.'
          : 'Could not load the file. Please try again.';
      try {
        const ct = res.headers.get('content-type') || '';
        if (ct.includes('application/json')) {
          const data = await res.json();
          msg = data?.message || data?.detail || msg;
        }
      } catch {
        // ignore JSON parse failure
      }
      throw new Error(msg);
    }

    const ct = (res.headers.get('content-type') || '').split(';', 1)[0].trim();
    const blob = await res.blob();
    return blob.type || !ct ? blob : new Blob([blob], { type: ct });
  },
  downloadFile: async (downloadUrl, filename = 'download', _retried = false) => {
    const blob = await api.fetchFileBlob(downloadUrl, {}, _retried);
    const objectUrl = URL.createObjectURL(blob);
    try {
      const link = document.createElement('a');
      link.href = objectUrl;
      link.download = filename || 'download';
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
    } finally {
      setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    }
    return blob;
  },
  deleteFile: (id) => request(`/files/${id}`, { method: 'DELETE' }),

  // Multimodal
  transcribeAudio: (blob, filename = 'voice.webm', language = 'auto', signal) => {
    const form = new FormData();
    form.append('audio', blob, filename);
    if (language && language !== 'auto') {
      form.append('language', language);
    }
    return request('/multimodal/speech/transcribe', {
      method: 'POST',
      body: form,
      signal,
    });
  },
  synthesizeSpeech: async (text, { language = 'auto', voice = null, signal } = {}, _retried = false) => {
    const token = getStoredToken();
    const requestId = createRequestId();
    const headers = { 'Content-Type': 'application/json', 'X-Request-ID': requestId };
    if (token) headers.Authorization = `Bearer ${token}`;

    const body = { text };
    if (language && language !== 'auto') body.language = language;
    if (voice) body.voice = voice;

    const url = `${API_BASE}/multimodal/speech/synthesize`;
    const startedAt = performance.now();
    logApiRequest({ requestId, method: 'POST', url, body });

    let res;
    try {
      res = await fetch(url, {
        method: 'POST',
        headers,
        body: JSON.stringify(body),
        signal,
      });
    } catch (err) {
      logApiError({
        requestId,
        method: 'POST',
        url,
        durationMs: Math.round(performance.now() - startedAt),
        error: err,
      });
      if (err?.name === 'AbortError') throw err;
      throw new Error('Cannot reach the server. Please make sure the backend is running.');
    }

    const durationMs = Math.round(performance.now() - startedAt);
    const serverRequestId = res.headers.get('x-request-id');
    logApiResponse({
      requestId,
      serverRequestId,
      method: 'POST',
      url,
      status: res.status,
      durationMs,
      retried: _retried,
    });

    if (res.status === 401 && !_retried) {
      const newToken = await refreshAccessToken();
      if (newToken) {
        return api.synthesizeSpeech(text, { language, voice, signal }, true);
      }
    }

    if (!res.ok) {
      let msg = 'Could not generate speech audio. Please try again.';
      try {
        const ct = res.headers.get('content-type') || '';
        if (ct.includes('application/json')) {
          const data = await res.json();
          msg = data?.message || data?.detail || msg;
        }
      } catch {
        // ignore JSON parse error
      }
      throw new Error(msg);
    }

    const ct = (res.headers.get('content-type') || '').toLowerCase();
    const mime = ct.split(';', 1)[0].trim();
    if (!mime.startsWith('audio/')) {
      throw new Error('The server returned an invalid audio response.');
    }
    const rawBlob = await res.blob();
    if (!rawBlob || rawBlob.size <= 44) {
      throw new Error('Generated audio was empty or invalid.');
    }
    return rawBlob.type && rawBlob.type.startsWith('audio/')
      ? rawBlob
      : new Blob([rawBlob], { type: mime });
  },
  generateImage: (payload) =>
    request('/multimodal/image/generate', { method: 'POST', body: payload }),
  getImagePresets: () => request('/multimodal/image/presets'),
  transformImage: (payload) =>
    request('/multimodal/image/transform', { method: 'POST', body: payload }),
  extractOcr: (fileId) =>
    request('/multimodal/ocr/extract', { method: 'POST', body: { file_id: fileId } }),
  multimodalCapabilities: () => request('/multimodal/capabilities'),
  uploadVideo: (file) => {
    const form = new FormData();
    form.append('file', file);
    return request('/multimodal/video/upload', { method: 'POST', body: form });
  },
  summarizeVideo: (fileId, maxFrames = null) =>
    request(
      `/multimodal/video/${fileId}/summarize${maxFrames ? `?max_frames=${encodeURIComponent(maxFrames)}` : ''}`,
      { method: 'POST' }
    ),
  askVideo: (fileId, question, maxFrames = null) =>
    request(`/multimodal/video/${fileId}/ask`, {
      method: 'POST',
      body: { question, max_frames: maxFrames },
    }),

  // Code Workspace (delegated to modular workspaceApi.js)
  ...createWorkspaceApi({ request, buildFileUrl }),
};
