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
    try {
      const res = await fetch(`${API_BASE}/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: refreshToken }),
      });
      if (!res.ok) {
        notifySessionExpired();
        return null;
      }
      const data = await res.json();
      if (!data?.access_token) {
        notifySessionExpired();
        return null;
      }
      setAuthTokens(data.access_token, data.refresh_token ?? refreshToken);
      window.dispatchEvent(
        new CustomEvent('ascen:token-refreshed', { detail: { token: data.access_token } })
      );
      return data.access_token;
    } catch {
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
  const headers = { ...(options.headers || {}) };

  if (token && !headers.Authorization) {
    headers.Authorization = `Bearer ${token}`;
  }
  if (!(options.body instanceof FormData) && options.body && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }

  let res;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      ...options,
      headers,
      body:
        options.body instanceof FormData || typeof options.body === 'string'
          ? options.body
          : options.body
          ? JSON.stringify(options.body)
          : undefined,
    });
  } catch {
    throw new Error('Cannot reach the server. Please make sure the backend is running.');
  }

  // Single-flight transparent refresh on 401 (never loops; skips auth endpoints)
  if (res.status === 401 && !_retried && !NO_REFRESH_PATHS.has(path)) {
    const newToken = await refreshAccessToken();
    if (newToken) {
      const retryHeaders = { ...(options.headers || {}), Authorization: `Bearer ${newToken}` };
      return request(path, { ...options, headers: retryHeaders }, true);
    }
  }

  if (res.status === 204) {
    return null;
  }

  let data = null;
  const contentType = res.headers.get('content-type') || '';
  if (contentType.includes('application/json')) {
    data = await res.json();
  }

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

  // Autonomous Agent Goals
  listAgentTools: () => request('/agent/tools'),
  sandboxStatus: () => request('/agent/sandbox/status'),
  runGoal: (payload) => request('/agent/goals', { method: 'POST', body: payload }),
  getGoal: (id) => request(`/agent/goals/${id}`),
  verifyGoal: (id, payload = {}) =>
    request(`/agent/goals/${id}/verify`, { method: 'POST', body: payload }),
  resumeGoal: (id) => request(`/agent/goals/${id}/resume`, { method: 'POST' }),
  cancelGoal: (id) => request(`/agent/goals/${id}/cancel`, { method: 'POST' }),

  // Conversations & Chat
  listConversations: (projectId) =>
    request(`/conversations${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ''}`),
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

  // Projects
  listProjects: () => request('/projects'),
  createProject: (payload) => request('/projects', { method: 'POST', body: payload }),
  updateProject: (id, payload) =>
    request(`/projects/${id}`, { method: 'PATCH', body: payload }),
  deleteProject: (id) => request(`/projects/${id}`, { method: 'DELETE' }),

  // Tasks
  listTasks: (params = {}) => {
    const qs = new URLSearchParams();
    if (params.status_filter) qs.set('status_filter', params.status_filter);
    if (params.project_id) qs.set('project_id', params.project_id);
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
  uploadFile: (file, projectId = null) => {
    const form = new FormData();
    form.append('file', file);
    if (projectId) form.append('project_id', projectId);
    return request('/files/upload', { method: 'POST', body: form });
  },
  listFiles: (projectId) =>
    request(`/files${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ''}`),
  listConversationFiles: (conversationId) =>
    request(`/files/conversation/${encodeURIComponent(conversationId)}`),
  generateFiles: (payload) =>
    request('/files/generate', { method: 'POST', body: payload }),
  packageConversationZip: (conversationId, filename = 'conversation_files.zip') =>
    request(
      `/files/conversation/${encodeURIComponent(conversationId)}/zip?filename=${encodeURIComponent(filename)}`,
      { method: 'POST' }
    ),
  fetchFileBlob: async (downloadUrl, _retried = false) => {
    const token = getStoredToken();
    const headers = {};
    if (token) headers.Authorization = `Bearer ${token}`;

    const fullUrl = downloadUrl.includes('download=')
      ? downloadUrl
      : `${downloadUrl}${downloadUrl.includes('?') ? '&' : '?'}download=1`;

    let res;
    try {
      res = await fetch(fullUrl, { method: 'GET', headers });
    } catch {
      throw new Error('Cannot reach the server to load this file.');
    }

    if (res.status === 401 && !_retried) {
      const newToken = await refreshAccessToken();
      if (newToken) {
        return api.fetchFileBlob(downloadUrl, true);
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
    const blob = await api.fetchFileBlob(downloadUrl, _retried);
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
    const headers = { 'Content-Type': 'application/json' };
    if (token) headers.Authorization = `Bearer ${token}`;

    const body = { text };
    if (language && language !== 'auto') body.language = language;
    if (voice) body.voice = voice;

    let res;
    try {
      res = await fetch(`${API_BASE}/multimodal/speech/synthesize`, {
        method: 'POST',
        headers,
        body: JSON.stringify(body),
        signal,
      });
    } catch (err) {
      if (err?.name === 'AbortError') throw err;
      throw new Error('Cannot reach the server. Please make sure the backend is running.');
    }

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
  extractOcr: (fileId) =>
    request('/multimodal/ocr/extract', { method: 'POST', body: { file_id: fileId } }),
  multimodalCapabilities: () => request('/multimodal/capabilities'),
  uploadVideo: (file, projectId = null) => {
    const form = new FormData();
    form.append('file', file);
    if (projectId) form.append('project_id', projectId);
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

  // Code Workspace
  listWorkspaces: (conversationId) =>
    request(
      `/workspaces${conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : ''}`
    ),
  uploadWorkspaceZip: (file, name = null) => {
    const form = new FormData();
    form.append('file', file);
    if (name) form.append('name', name);
    return request('/workspaces/upload-zip', { method: 'POST', body: form });
  },
  uploadWorkspaceFolder: (fileList, name = null, conversationId = null) => {
    const form = new FormData();
    const paths = [];
    const skipDirs = new Set(['.git', 'node_modules', '.venv', 'venv', '__pycache__']);
    for (const f of fileList) {
      const rel = f.webkitRelativePath || f.name;
      const parts = rel.replace(/\\/g, '/').split('/');
      if (parts.slice(0, -1).some((p) => skipDirs.has(p.toLowerCase()))) {
        continue;
      }
      form.append('files', f, f.name);
      paths.push(rel);
    }
    if (paths.length === 0) {
      return Promise.reject(
        new Error('No uploadable project files were found in the selected folder.')
      );
    }
    form.append('paths', JSON.stringify(paths));
    if (name) form.append('name', name);
    if (conversationId) form.append('conversation_id', conversationId);
    return request('/workspaces/upload-folder', { method: 'POST', body: form });
  },
  getWorkspace: (id) => request(`/workspaces/${id}`),
  deleteWorkspace: (id) => request(`/workspaces/${id}`, { method: 'DELETE' }),
  getWorkspaceFile: (id, filePath) =>
    request(`/workspaces/${id}/file?path=${encodeURIComponent(filePath)}`),
  saveWorkspaceFile: (id, payload) =>
    request(`/workspaces/${id}/file`, { method: 'PUT', body: payload }),
  renameWorkspaceFile: (id, oldPath, newPath) =>
    request(`/workspaces/${id}/file/rename`, {
      method: 'POST',
      body: { old_path: oldPath, new_path: newPath },
    }),
  deleteWorkspaceFile: (id, filePath, confirmed = false) =>
    request(`/workspaces/${id}/file/delete`, {
      method: 'POST',
      body: { path: filePath, confirmed },
    }),
  editWorkspace: (id, payload) =>
    request(`/workspaces/${id}/edit`, { method: 'POST', body: payload }),
  runWorkspaceAgent: (id, payload) =>
    request(`/workspaces/${id}/agent/run`, { method: 'POST', body: payload }),
  cancelWorkspaceAgent: (id, taskId) =>
    request(`/workspaces/${id}/agent/${taskId}/cancel`, { method: 'POST' }),
  resumeWorkspaceAgent: (id, taskId) =>
    request(`/workspaces/${id}/agent/${taskId}/resume`, { method: 'POST' }),
  getWorkspaceUsage: (id, taskId = null) =>
    request(
      `/workspaces/${id}/agent/usage${taskId ? `?task_id=${encodeURIComponent(taskId)}` : ''}`
    ),
  applyWorkspaceChanges: (id, approvedDeletions = [], runVerification = true) =>
    request(`/workspaces/${id}/changes/apply`, {
      method: 'POST',
      body: { approved_deletions: approvedDeletions, run_verification: runVerification },
    }),
  applyWorkspaceFileChange: (id, filePath, approvedDeletion = false, runVerification = true, expectedBaseHash = null) =>
    request(`/workspaces/${id}/changes/apply-file`, {
      method: 'POST',
      body: {
        path: filePath,
        approved_deletion: approvedDeletion,
        run_verification: runVerification,
        ...(expectedBaseHash ? { expected_base_hash: expectedBaseHash } : {}),
      },
    }),
  rejectWorkspaceFileChange: (id, filePath) =>
    request(`/workspaces/${id}/changes/reject-file`, {
      method: 'POST',
      body: { path: filePath },
    }),
  rejectWorkspaceChanges: (id) =>
    request(`/workspaces/${id}/changes/reject`, { method: 'POST' }),
  undoWorkspaceChanges: (id) =>
    request(`/workspaces/${id}/changes/undo`, { method: 'POST' }),
  getWorkspaceSummary: (id) => request(`/workspaces/${id}/summary`),
  getWorkspaceGitStatus: (id) => request(`/workspaces/${id}/git-status`),
  getWorkspaceApiMap: (id) => request(`/workspaces/${id}/api-map`),
  getWorkspaceRelated: (id, filePath) =>
    request(`/workspaces/${id}/related?path=${encodeURIComponent(filePath)}`),
  searchWorkspaceCode: (id, q, glob = '') =>
    request(
      `/workspaces/${id}/search?q=${encodeURIComponent(q)}${glob ? `&glob=${encodeURIComponent(glob)}` : ''}`
    ),
  uploadWorkspaceAdditionalFiles: (id, fileList, overwrite = false) => {
    const form = new FormData();
    const paths = [];
    for (const f of fileList) {
      form.append('files', f, f.name);
      paths.push(f.webkitRelativePath || f.name);
    }
    form.append('paths', JSON.stringify(paths));
    form.append('overwrite', String(Boolean(overwrite)));
    return request(`/workspaces/${id}/files/upload`, { method: 'POST', body: form });
  },
  listWorkspaceAgentRuns: (id, limit = 20) =>
    request(`/workspaces/${id}/agent/runs?limit=${encodeURIComponent(limit)}`),
  clearWorkspaceChat: (id) =>
    request(`/workspaces/${id}/chat/clear`, { method: 'POST' }),
  runWorkspaceAiAction: (id, payload) =>
    request(`/workspaces/${id}/ai-action`, { method: 'POST', body: payload }),
  getTerminalRuntimes: (id) => request(`/workspaces/${id}/terminal/runtimes`),
  getTerminalHistory: (id, limit = 20) =>
    request(`/workspaces/${id}/terminal/history?limit=${encodeURIComponent(limit)}`),
  runTerminalCommand: (id, payload) =>
    request(`/workspaces/${id}/terminal/run`, { method: 'POST', body: payload }),
  cancelTerminalCommand: (id, executionId) =>
    request(`/workspaces/${id}/terminal/${executionId}/cancel`, { method: 'POST' }),
  verifyWorkspace: (id, payloadOrAllowNetwork = false) => {
    const body =
      typeof payloadOrAllowNetwork === 'boolean'
        ? { allow_network: payloadOrAllowNetwork }
        : payloadOrAllowNetwork || {};
    return request(`/workspaces/${id}/verify`, { method: 'POST', body });
  },
  analyzeWorkspaceUniversal: (id) => request(`/workspaces/${id}/universal/analyze`),
  getUniversalRuntimes: (id) => request(`/workspaces/${id}/runtimes`),
  pullRuntimeImage: (id, payload) =>
    request(`/workspaces/${id}/runtimes/pull`, { method: 'POST', body: payload }),
  listWorkspaceServices: (id) => request(`/workspaces/${id}/services`),
  startWorkspaceService: (id, payload) =>
    request(`/workspaces/${id}/services/start`, { method: 'POST', body: payload }),
  stopWorkspaceService: (id, serviceId) =>
    request(`/workspaces/${id}/services/${serviceId}/stop`, { method: 'POST' }),
  restartWorkspaceService: (id, serviceId) =>
    request(`/workspaces/${id}/services/${serviceId}/restart`, { method: 'POST' }),
  getWorkspaceServiceLogs: (id, serviceId, tail = 150) =>
    request(`/workspaces/${id}/services/${serviceId}/logs?tail=${encodeURIComponent(tail)}`),
  checkWorkspaceServiceHealth: (id, serviceId) =>
    request(`/workspaces/${id}/services/${serviceId}/health`),
  downloadWorkspaceUrl: (id) => buildFileUrl(`/api/v1/workspaces/${id}/download`),
};
