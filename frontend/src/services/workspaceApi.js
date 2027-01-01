const EXCLUDED_DIRS = new Set([
  '.git',
  '.hg',
  '.svn',
  'node_modules',
  '.venv',
  'venv',
  'env',
  '__pycache__',
  '.pytest_cache',
  '.mypy_cache',
  '.ruff_cache',
  '.next',
  '.nuxt',
  '.turbo',
  'dist',
  'build',
  'target',
  'out',
  'coverage',
  '.cache',
  '.gradle',
  '.idea',
  '.vscode',
  'bin',
  'obj',
]);

const BLOCKED_EXTENSIONS = new Set([
  '.exe', '.dll', '.so', '.dylib', '.bin', '.msi', '.bat', '.cmd',
  '.ps1', '.com', '.scr', '.vbs', '.p12', '.pfx', '.pem', '.key',
  '.jks', '.keystore', '.kdbx', '.db', '.sqlite', '.sqlite3',
  '.zip', '.tar', '.gz', '.7z', '.rar', '.jar', '.war', '.class',
  '.pyc', '.pyo', '.pyd', '.whl', '.iso', '.dmg',
  '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.mp3', '.mp4',
  '.wav', '.avi', '.mov', '.pdf', '.woff', '.woff2', '.ttf', '.eot',
]);

const OS_JUNK_FILES = new Set(['.ds_store', 'thumbs.db', 'desktop.ini']);

const SECRET_FILE_RE =
  /(^|\/)\.env($|\.(?!example$|sample$|template$).+)|credentials\.json$|secrets?\.(json|ya?ml|toml|txt|py)$|id_(rsa|ed25519|ecdsa|dsa)$|service[-_]?account.*\.json$/i;

const MAX_WORKSPACE_FILES = 400;
const MAX_SINGLE_FILE_BYTES = 1 * 1024 * 1024; // 1 MB per file
const MAX_TOTAL_WORKSPACE_BYTES = 15 * 1024 * 1024; // 15 MB total

function shouldSkipUploadFile(file, relPath) {
  const normalized = String(relPath || file?.name || '').replace(/\\/g, '/');
  const parts = normalized.split('/').filter(Boolean);
  if (parts.length === 0) return true;
  if (parts.slice(0, -1).some((p) => EXCLUDED_DIRS.has(p.toLowerCase()))) return true;
  const fileName = parts[parts.length - 1].toLowerCase();
  if (OS_JUNK_FILES.has(fileName)) return true;
  if (SECRET_FILE_RE.test(normalized)) return true;
  const dotIdx = fileName.lastIndexOf('.');
  if (dotIdx > 0 && !fileName.endsWith('.env.example')) {
    const ext = fileName.slice(dotIdx);
    if (BLOCKED_EXTENSIONS.has(ext)) return true;
  }
  if (typeof file?.size === 'number' && file.size > MAX_SINGLE_FILE_BYTES) return true;
  return false;
}

async function buildFilteredFolderForm(fileList) {
  const form = new FormData();
  const paths = [];
  let totalBytes = 0;

  for (const f of fileList) {
    if (paths.length >= MAX_WORKSPACE_FILES) break;
    const rel = f.webkitRelativePath || f.name;
    if (shouldSkipUploadFile(f, rel)) continue;
    const size = typeof f.size === 'number' ? f.size : 0;
    if (totalBytes + size > MAX_TOTAL_WORKSPACE_BYTES) continue;

    // Buffer file bytes in memory so locked/stale disk handles cannot abort the whole multipart upload
    let blob;
    try {
      const buf = await f.arrayBuffer();
      if (buf.byteLength > MAX_SINGLE_FILE_BYTES) continue;
      if (totalBytes + buf.byteLength > MAX_TOTAL_WORKSPACE_BYTES) continue;
      blob = new Blob([buf], { type: f.type || 'application/octet-stream' });
      totalBytes += buf.byteLength;
    } catch {
      continue;
    }
    form.append('files', blob, f.name);
    paths.push(rel);
  }
  return { form, paths };
}

/**
 * Dedicated Code Workspace API client factory.
 * Preserves identical URL, method, payload, and auth contracts to api.js.
 */
export function createWorkspaceApi({ request, buildFileUrl }) {
  return {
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
    openWorkspaceFromFile: (fileId, name = null) =>
      request(
        `/workspaces/from-file/${encodeURIComponent(fileId)}${
          name ? `?name=${encodeURIComponent(name)}` : ''
        }`,
        { method: 'POST' }
      ),
    uploadWorkspaceFolder: async (fileList, name = null, conversationId = null) => {
      const { form, paths } = await buildFilteredFolderForm(fileList);
      if (paths.length === 0) {
        throw new Error('No uploadable project files were found in the selected folder.');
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
    applyWorkspaceFileChange: (
      id,
      filePath,
      approvedDeletion = false,
      runVerification = true,
      expectedBaseHash = null
    ) =>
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
    listWorkspaceChats: (id, query = '') =>
      request(`/workspaces/${id}/chats${query ? `?q=${encodeURIComponent(query)}` : ''}`),
    createWorkspaceChat: (id, title = null) =>
      request(`/workspaces/${id}/chats`, {
        method: 'POST',
        body: title ? { title } : {},
      }),
    activateWorkspaceChat: (id, chatId) =>
      request(`/workspaces/${id}/chats/${chatId}/activate`, { method: 'POST' }),
    renameWorkspaceChat: (id, chatId, title) =>
      request(`/workspaces/${id}/chats/${chatId}`, {
        method: 'PATCH',
        body: { title },
      }),
    deleteWorkspaceChat: (id, chatId) =>
      request(`/workspaces/${id}/chats/${chatId}`, { method: 'DELETE' }),
    clearWorkspaceChat: (id) =>
      request(`/workspaces/${id}/chat/clear`, { method: 'POST' }),
    runWorkspaceAiAction: (id, payload) =>
      request(`/workspaces/${id}/ai-action`, { method: 'POST', body: payload }),
    getTerminalRuntimes: (id) => request(`/workspaces/${id}/terminal/runtimes`),
    getPtyTerminalRuntimes: (id) => request(`/workspaces/${id}/terminal/pty-runtimes`),
    listPtyTerminalSessions: (id) => request(`/workspaces/${id}/terminal/sessions`),
    killPtyTerminalSession: (id, sessionId) =>
      request(`/workspaces/${id}/terminal/sessions/${encodeURIComponent(sessionId)}`, {
        method: 'DELETE',
      }),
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
    smokeCheckWorkspaceService: (id, serviceId) =>
      request(`/workspaces/${id}/services/${serviceId}/smoke-check`, { method: 'POST' }),
    autoRepairWorkspaceService: (id, serviceId, maxAttempts = 2, runSmokeCheck = true) =>
      request(
        `/workspaces/${id}/services/${serviceId}/auto-repair?max_attempts=${encodeURIComponent(maxAttempts)}&run_smoke_check=${encodeURIComponent(runSmokeCheck)}`,
        { method: 'POST' }
      ),
    listWorkspacePreviews: (id) => request(`/workspaces/${id}/previews`),
    verifyWorkspacePreview: (id, serviceId) =>
      request(`/workspaces/${id}/previews/${serviceId}/verify`, { method: 'POST' }),
    createPreviewSession: (id, serviceId) =>
      request(`/workspaces/${id}/previews/${serviceId}/session`, {
        method: 'POST',
        credentials: 'include',
      }),
    createLivePortSession: (id, containerPort) =>
      request(`/workspaces/${id}/live/${encodeURIComponent(containerPort)}/session`, {
        method: 'POST',
        credentials: 'include',
      }),
    downloadWorkspaceUrl: (id) => buildFileUrl(`/api/v1/workspaces/${id}/download`),
  };
}
