import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Code2,
  Download,
  FileCode2,
  FileDiff,
  Folder,
  FolderOpen,
  FolderUp,
  GitBranch,
  History,
  Loader2,
  Paperclip,
  RotateCcw,
  Save,
  Search,
  Send,
  ShieldAlert,
  Sparkles,
  Terminal,
  Trash2,
  Undo2,
  Upload,
  X,
} from 'lucide-react';
import { api } from '../services/api';
import MonacoCodeEditor from '../components/MonacoCodeEditor';
import TerminalPane from '../components/TerminalPane';

function buildFileTree(files) {
  const root = { name: '', path: '', type: 'dir', children: {} };
  for (const f of files) {
    const parts = f.path.split('/');
    let cur = root;
    let running = '';
    for (let i = 0; i < parts.length; i += 1) {
      const part = parts[i];
      running = running ? `${running}/${part}` : part;
      const isFile = i === parts.length - 1;
      if (isFile) {
        cur.children[part] = {
          name: part,
          path: f.path,
          type: 'file',
          meta: f,
        };
      } else {
        if (!cur.children[part]) {
          cur.children[part] = { name: part, path: running, type: 'dir', children: {} };
        }
        cur = cur.children[part];
      }
    }
  }
  return root;
}

function stageBadge(action) {
  if (action === 'create') {
    return { label: 'A', cls: 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300' };
  }
  if (action === 'update') {
    return { label: 'M', cls: 'bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300' };
  }
  if (action === 'delete') {
    return { label: 'D', cls: 'bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300' };
  }
  return null;
}

function verifyBadgeCls(val) {
  if (val === 'PASSED') return 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-800/60';
  if (val === 'FAILED') return 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/40 dark:text-rose-300 dark:border-rose-800/60';
  if (val === 'NOT APPLICABLE') return 'bg-slate-100 text-slate-500 border-slate-200 dark:bg-slate-800 dark:text-slate-400 dark:border-slate-700';
  return 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/40 dark:text-amber-300 dark:border-amber-800/60';
}

function TreeNode({ node, depth, expanded, onToggleDir, activePath, onSelectFile }) {
  const entries = Object.values(node.children || {}).sort((a, b) => {
    if (a.type !== b.type) return a.type === 'dir' ? -1 : 1;
    return a.name.localeCompare(b.name);
  });

  return entries.map((item) => {
    if (item.type === 'dir') {
      const isOpen = expanded[item.path] !== false;
      return (
        <div key={item.path}>
          <button
            type="button"
            onClick={() => onToggleDir(item.path)}
            style={{ paddingLeft: `${depth * 12 + 8}px` }}
            className="w-full flex items-center gap-1.5 rounded-lg py-1 pr-2 text-left text-xs font-medium text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800/70"
          >
            {isOpen ? (
              <ChevronDown className="h-3.5 w-3.5 shrink-0 text-slate-400" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5 shrink-0 text-slate-400" />
            )}
            {isOpen ? (
              <FolderOpen className="h-3.5 w-3.5 shrink-0 text-sky-500" />
            ) : (
              <Folder className="h-3.5 w-3.5 shrink-0 text-sky-500" />
            )}
            <span className="truncate">{item.name}</span>
          </button>
          {isOpen && (
            <TreeNode
              node={item}
              depth={depth + 1}
              expanded={expanded}
              onToggleDir={onToggleDir}
              activePath={activePath}
              onSelectFile={onSelectFile}
            />
          )}
        </div>
      );
    }

    const badge = stageBadge(item.meta?.staged_action);
    const active = activePath === item.path;
    return (
      <button
        key={item.path}
        type="button"
        onClick={() => onSelectFile(item.path)}
        style={{ paddingLeft: `${depth * 12 + 24}px` }}
        className={`w-full flex items-center justify-between gap-2 rounded-lg py-1 pr-2 text-left text-xs transition-colors ${
          active
            ? 'bg-sky-50 text-blue-700 dark:bg-violet-950/50 dark:text-violet-200 font-semibold'
            : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800/70'
        }`}
      >
        <span className="flex items-center gap-1.5 min-w-0">
          <FileCode2 className="h-3.5 w-3.5 shrink-0 text-slate-400" />
          <span className="truncate">{item.name}</span>
        </span>
        {badge && (
          <span className={`shrink-0 rounded px-1 text-[10px] font-bold ${badge.cls}`}>
            {badge.label}
          </span>
        )}
      </button>
    );
  });
}

function CodeLinesView({ content }) {
  const lines = (content || '').split('\n');
  return (
    <div className="font-mono text-xs leading-5 overflow-auto h-full bg-slate-950 text-slate-100 p-3">
      {lines.map((line, i) => (
        <div key={i} className="flex hover:bg-slate-900/80">
          <span className="w-10 shrink-0 select-none pr-3 text-right text-slate-500">
            {i + 1}
          </span>
          <span className="whitespace-pre">{line || ' '}</span>
        </div>
      ))}
    </div>
  );
}

function DiffLinesView({ diff }) {
  if (!diff) {
    return (
      <div className="flex h-full items-center justify-center text-xs text-slate-400">
        No line-level changes for this file.
      </div>
    );
  }
  const lines = diff.split('\n');
  return (
    <div className="font-mono text-xs leading-5 overflow-auto h-full bg-slate-950 text-slate-100 p-3">
      {lines.map((line, i) => {
        let cls = 'text-slate-300';
        if (line.startsWith('+') && !line.startsWith('+++')) {
          cls = 'bg-emerald-950/60 text-emerald-300';
        } else if (line.startsWith('-') && !line.startsWith('---')) {
          cls = 'bg-rose-950/60 text-rose-300';
        } else if (line.startsWith('@@')) {
          cls = 'bg-sky-950/60 text-sky-300 font-semibold';
        } else if (line.startsWith('---') || line.startsWith('+++')) {
          cls = 'text-slate-400 font-semibold';
        }
        return (
          <div key={i} className={`whitespace-pre px-2 ${cls}`}>
            {line || ' '}
          </div>
        );
      })}
    </div>
  );
}

export default function CodeWorkspacePage({ liveTaskEvent }) {
  const [workspaces, setWorkspaces] = useState([]);
  const [loadingList, setLoadingList] = useState(true);
  const [activeWs, setActiveWs] = useState(null);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const [fileQuery, setFileQuery] = useState('');
  const [expandedDirs, setExpandedDirs] = useState({});
  const [showExcluded, setShowExcluded] = useState(false);

  const [activeFile, setActiveFile] = useState(null);
  const [openTabs, setOpenTabs] = useState([]); // [{ path, dirty }]
  const [draftsByPath, setDraftsByPath] = useState({});
  const [editorTab, setEditorTab] = useState('code'); // code | diff | original | edit
  const [draftContent, setDraftContent] = useState('');
  const [savingFile, setSavingFile] = useState(false);
  const [showTerminal, setShowTerminal] = useState(false);
  const [showRelated, setShowRelated] = useState(false);
  const [relatedInfo, setRelatedInfo] = useState(null);
  const [applyingFile, setApplyingFile] = useState(null);

  const [instruction, setInstruction] = useState('');
  const [attachedPaths, setAttachedPaths] = useState([]);
  const [editingAi, setEditingAi] = useState(false);
  const [applying, setApplying] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const [approvedDeletes, setApprovedDeletes] = useState({});
  const [showReviewPanel, setShowReviewPanel] = useState(false);
  const [sandboxStatus, setSandboxStatus] = useState(null);
  const [sandboxError, setSandboxError] = useState(false);
  const [activeAgentTaskId, setActiveAgentTaskId] = useState(null);
  const [resumableTaskId, setResumableTaskId] = useState(null);
  const [agentPlan, setAgentPlan] = useState([]);
  const [agentEvents, setAgentEvents] = useState([]);
  const [agentUsage, setAgentUsage] = useState(null);

  const folderInputRef = useRef(null);
  const zipInputRef = useRef(null);
  const chatEndRef = useRef(null);

  const loadSandboxStatus = useCallback(async () => {
    setSandboxError(false);
    try {
      const status = await api.sandboxStatus();
      setSandboxStatus(status || null);
    } catch {
      setSandboxStatus(null);
      setSandboxError(true);
    }
  }, []);

  const loadList = useCallback(async () => {
    setLoadingList(true);
    try {
      const items = await api.listWorkspaces();
      setWorkspaces(Array.isArray(items) ? items : []);
    } catch (err) {
      setError(err?.message || 'Could not load workspaces.');
    } finally {
      setLoadingList(false);
    }
  }, []);

  useEffect(() => {
    loadList();
    loadSandboxStatus();
  }, [loadList, loadSandboxStatus]);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [activeWs?.conversation_history?.length]);

  const refreshUsage = useCallback(async (wsId, taskId = null) => {
    try {
      const data = await api.getWorkspaceUsage(wsId, taskId);
      setAgentUsage(data);
      if (data?.last_resumable_task_id && !data?.active_task_id) {
        setResumableTaskId((prev) => prev || data.last_resumable_task_id);
      }
      if (data?.active_task_id) {
        setActiveAgentTaskId(data.active_task_id);
        setEditingAi(true);
      }
    } catch {
      // ignore usage poll errors
    }
  }, []);

  // Consume live Phase 2 WebSocket agent events scoped to the open workspace
  useEffect(() => {
    if (!liveTaskEvent || !activeWs) return;
    const { event, data } = liveTaskEvent;
    if (!data || data.workspace_id !== activeWs.id) return;

    if (event === 'agent_plan') {
      setAgentPlan(Array.isArray(data.steps) ? data.steps : []);
      if (data.task_id) setActiveAgentTaskId(data.task_id);
    } else if (event === 'agent_subtask_started' || event === 'agent_subtask_completed') {
      const step = data.step;
      if (step?.key) {
        setAgentPlan((prev) =>
          prev.map((s) => (s.key === step.key ? { ...s, status: step.status } : s))
        );
      }
    } else if (event === 'agent_tool_call') {
      setAgentEvents((prev) => [
        ...prev.slice(-19),
        { kind: 'call', text: `Calling ${data.tool}${data.path ? ` (${data.path})` : ''}…` },
      ]);
    } else if (event === 'agent_tool_result') {
      setAgentEvents((prev) => [
        ...prev.slice(-19),
        { kind: data.ok ? 'ok' : 'err', text: data.summary || `${data.tool} done` },
      ]);
    } else if (event === 'agent_repair') {
      setAgentEvents((prev) => [
        ...prev.slice(-19),
        { kind: 'repair', text: `Auto-repair attempt ${data.attempt}/${data.max_attempts}` },
      ]);
    } else if (event === 'agent_usage') {
      setAgentUsage({
        task: {
          total_tokens: data.task_tokens_used || 0,
          turn_count: data.turns_used || 0,
          tokens_thinking: data.tokens_thinking || 0,
          tokens_cached: data.tokens_cached || 0,
        },
        daily_tokens_used: data.daily_tokens_used || 0,
        limits: {
          max_task_tokens: data.task_tokens_limit || 120000,
          max_turns_per_task: data.turns_limit || 12,
          max_user_daily_tokens: data.daily_tokens_limit || 500000,
        },
      });
    } else if (event === 'agent_staged') {
      // Keep editingAi/activeAgentTaskId active until terminal event arrives (completed/cancelled/error)
      api.getWorkspace(activeWs.id).then((detail) => {
        setActiveWs(detail);
        if (detail.staged_changes?.status === 'pending') {
          setShowReviewPanel(true);
        }
      }).catch(() => {});
    } else if (event === 'agent_completed') {
      setEditingAi(false);
      setActiveAgentTaskId(null);
      setResumableTaskId(null);
      api.getWorkspace(activeWs.id).then((detail) => {
        setActiveWs(detail);
        if (detail.staged_changes?.status === 'pending') {
          setShowReviewPanel(true);
        }
      }).catch(() => {});
      if (data.summary) {
        setNotice(data.verification_status ? `Done — ${data.verification_status} (static-only)` : 'Agent completed.');
      }
    } else if (event === 'agent_cancelled') {
      setEditingAi(false);
      setActiveAgentTaskId(null);
      setResumableTaskId(data.task_id || null);
      setNotice('Agent stopped. Any already-staged changes were preserved.');
      api.getWorkspace(activeWs.id).then(setActiveWs).catch(() => {});
    } else if (event === 'agent_error') {
      setEditingAi(false);
      setActiveAgentTaskId(null);
      setResumableTaskId(data.task_id || null);
      setError(data.message || 'Agent run failed.');
      api.getWorkspace(activeWs.id).then(setActiveWs).catch(() => {});
    }
  }, [liveTaskEvent, activeWs]);

  const openWorkspace = useCallback(async (wsId) => {
    setError('');
    setNotice('');
    try {
      const detail = await api.getWorkspace(wsId);
      setActiveWs(detail);
      setActiveFile(null);
      setOpenTabs([]);
      setDraftsByPath({});
      setRelatedInfo(null);
      setExpandedDirs({});
      setApprovedDeletes({});
      setAttachedPaths([]);
      setAgentPlan([]);
      setAgentEvents([]);
      setActiveAgentTaskId(null);
      setResumableTaskId(null);
      setShowReviewPanel(Boolean(detail.staged_changes?.status === 'pending'));
      refreshUsage(wsId);
      const firstStaged =
        detail.staged_changes?.status === 'pending' && detail.staged_changes?.edits?.[0]?.path;
      const firstPath = firstStaged || detail.files?.[0]?.path;
      if (firstPath) {
        const fData = await api.getWorkspaceFile(wsId, firstPath);
        setActiveFile(fData);
        setOpenTabs([{ path: fData.path, dirty: false }]);
        setDraftContent(fData.content || '');
        setDraftsByPath({ [fData.path]: fData.content || '' });
        setEditorTab(fData.staged_action ? 'diff' : 'code');
        api.getWorkspaceRelated(wsId, fData.path).then(setRelatedInfo).catch(() => setRelatedInfo(null));
      }
    } catch (err) {
      setError(err?.message || 'Could not open workspace.');
    }
  }, []);

  const selectFile = useCallback(
    async (filePath) => {
      if (!activeWs) return;
      setError('');
      try {
        const fData = await api.getWorkspaceFile(activeWs.id, filePath);
        setActiveFile(fData);
        setOpenTabs((prev) =>
          prev.some((t) => t.path === fData.path) ? prev : [...prev, { path: fData.path, dirty: false }]
        );
        const existingDraft = draftsByPath[fData.path];
        setDraftContent(existingDraft !== undefined ? existingDraft : (fData.content || ''));
        setEditorTab(fData.staged_action ? 'diff' : 'code');
        api.getWorkspaceRelated(activeWs.id, fData.path).then(setRelatedInfo).catch(() => setRelatedInfo(null));
      } catch (err) {
        setError(err?.message || 'Could not read file.');
      }
    },
    [activeWs, draftsByPath]
  );

  const handleCloseTab = (tabPath, e) => {
    e?.stopPropagation();
    setOpenTabs((prev) => {
      const remaining = prev.filter((t) => t.path !== tabPath);
      if (activeFile?.path === tabPath) {
        if (remaining.length > 0) {
          selectFile(remaining[remaining.length - 1].path);
        } else {
          setActiveFile(null);
          setRelatedInfo(null);
        }
      }
      return remaining;
    });
    setDraftsByPath((prev) => {
      const next = { ...prev };
      delete next[tabPath];
      return next;
    });
  };

  const handleDraftChange = (val) => {
    setDraftContent(val);
    if (!activeFile) return;
    setDraftsByPath((prev) => ({ ...prev, [activeFile.path]: val }));
    const isDirty = val !== (activeFile.content || '');
    setOpenTabs((prev) =>
      prev.map((t) => (t.path === activeFile.path ? { ...t, dirty: isDirty } : t))
    );
  };

  const handleApplySingleFile = async (relPath, isDelete = false) => {
    if (!activeWs) return;
    if (isDelete && !approvedDeletes[relPath]) {
      setError(`Check the deletion approval box for ${relPath} before applying.`);
      return;
    }
    setApplyingFile(relPath);
    setError('');
    try {
      const res = await api.applyWorkspaceFileChange(activeWs.id, relPath, Boolean(approvedDeletes[relPath]), true);
      setActiveWs(res.workspace);
      if (activeFile?.path === relPath) {
        try {
          const refreshed = await api.getWorkspaceFile(activeWs.id, relPath);
          setActiveFile(refreshed);
          setDraftContent(refreshed.content || '');
          setEditorTab('code');
        } catch {
          setActiveFile(null);
        }
      }
      setNotice(res.message);
    } catch (err) {
      setError(err?.message || 'Could not apply file change.');
    } finally {
      setApplyingFile(null);
    }
  };

  const handleRejectSingleFile = async (relPath) => {
    if (!activeWs) return;
    setApplyingFile(relPath);
    setError('');
    try {
      const res = await api.rejectWorkspaceFileChange(activeWs.id, relPath);
      setActiveWs(res.workspace);
      if (activeFile?.path === relPath) {
        try {
          const refreshed = await api.getWorkspaceFile(activeWs.id, relPath);
          setActiveFile(refreshed);
          setDraftContent(refreshed.content || '');
          setEditorTab('code');
        } catch {
          setActiveFile(null);
        }
      }
      setNotice(res.message);
    } catch (err) {
      setError(err?.message || 'Could not reject file change.');
    } finally {
      setApplyingFile(null);
    }
  };

  const handleAiQuickAction = async (action, errorOutput = null) => {
    if (!activeWs || editingAi) return;
    setEditingAi(true);
    setError('');
    setNotice('');
    setAgentPlan([]);
    setAgentEvents([]);
    try {
      const started = await api.runWorkspaceAiAction(activeWs.id, {
        action,
        path: activeFile?.path || null,
        selected_code: activeFile ? draftContent.slice(0, 8000) : null,
        error_output: errorOutput,
      });
      setActiveAgentTaskId(started.task_id);
      refreshUsage(activeWs.id, started.task_id);
      try {
        setActiveWs(await api.getWorkspace(activeWs.id));
      } catch {
        // ignore
      }
    } catch (err) {
      setEditingAi(false);
      setError(err?.message || `Could not run ${action} action.`);
    }
  };

  const handleUploadZip = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setUploading(true);
    setError('');
    try {
      const detail = await api.uploadWorkspaceZip(file);
      await loadList();
      setActiveWs(detail);
      setActiveFile(null);
      setShowReviewPanel(false);
      if (detail.files?.[0]?.path) {
        const fData = await api.getWorkspaceFile(detail.id, detail.files[0].path);
        setActiveFile(fData);
        setDraftContent(fData.content || '');
        setEditorTab('code');
      }
      setNotice(`Imported ${detail.files.length} file(s) from ${file.name}.`);
    } catch (err) {
      setError(err?.message || 'ZIP upload failed.');
    } finally {
      setUploading(false);
    }
  };

  const handleUploadFolder = async (e) => {
    const fileList = Array.from(e.target.files || []);
    e.target.value = '';
    if (fileList.length === 0) return;
    setUploading(true);
    setError('');
    try {
      const firstRel = fileList[0].webkitRelativePath || '';
      const folderName = firstRel.includes('/') ? firstRel.split('/')[0] : 'Uploaded Folder';
      const detail = await api.uploadWorkspaceFolder(fileList, folderName);
      await loadList();
      setActiveWs(detail);
      setActiveFile(null);
      setShowReviewPanel(false);
      if (detail.files?.[0]?.path) {
        const fData = await api.getWorkspaceFile(detail.id, detail.files[0].path);
        setActiveFile(fData);
        setDraftContent(fData.content || '');
        setEditorTab('code');
      }
      setNotice(`Imported ${detail.files.length} file(s) from folder "${detail.name}".`);
    } catch (err) {
      setError(err?.message || 'Folder upload failed.');
    } finally {
      setUploading(false);
    }
  };

  const handleDeleteWorkspace = async (wsId) => {
    setError('');
    try {
      await api.deleteWorkspace(wsId);
      if (activeWs?.id === wsId) {
        setActiveWs(null);
        setActiveFile(null);
      }
      await loadList();
    } catch (err) {
      setError(err?.message || 'Could not delete workspace.');
    }
  };

  const handleSaveFile = async () => {
    if (!activeWs || !activeFile) return;
    setSavingFile(true);
    setError('');
    try {
      const updated = await api.saveWorkspaceFile(activeWs.id, {
        path: activeFile.path,
        content: draftContent,
        summary: `Manual edit to ${activeFile.path}`,
      });
      setActiveFile(updated);
      setDraftsByPath((prev) => ({ ...prev, [activeFile.path]: updated.content || '' }));
      setOpenTabs((prev) =>
        prev.map((t) => (t.path === activeFile.path ? { ...t, dirty: false } : t))
      );
      const detail = await api.getWorkspace(activeWs.id);
      setActiveWs(detail);
      setEditorTab('code');
      setNotice(`Saved ${activeFile.path}.`);
    } catch (err) {
      setError(err?.message || 'Could not save file.');
    } finally {
      setSavingFile(false);
    }
  };

  const handleAiEdit = async (e) => {
    e?.preventDefault();
    if (!activeWs || !instruction.trim() || editingAi) return;
    const text = instruction.trim();
    setInstruction('');
    setEditingAi(true);
    setError('');
    setNotice('');
    setAgentPlan([]);
    setAgentEvents([]);
    setResumableTaskId(null);
    try {
      const started = await api.runWorkspaceAgent(activeWs.id, {
        instruction: text,
        active_file: activeFile?.path || null,
        attached_paths: attachedPaths,
      });
      setActiveAgentTaskId(started.task_id);
      setAttachedPaths([]);
      setApprovedDeletes({});
      refreshUsage(activeWs.id, started.task_id);
      // Reload immediately so the user prompt appears right away
      try {
        setActiveWs(await api.getWorkspace(activeWs.id));
      } catch {
        // ignore refresh error
      }
    } catch (err) {
      setEditingAi(false);
      setError(err?.message || 'AI agent request failed.');
    }
  };

  const handleCancelAgent = async () => {
    if (!activeWs || !activeAgentTaskId) return;
    try {
      await api.cancelWorkspaceAgent(activeWs.id, activeAgentTaskId);
    } catch (err) {
      setError(err?.message || 'Could not cancel running agent.');
    }
  };

  const handleResumeAgent = async () => {
    if (!activeWs || !resumableTaskId || editingAi) return;
    setEditingAi(true);
    setError('');
    try {
      const res = await api.resumeWorkspaceAgent(activeWs.id, resumableTaskId);
      setActiveAgentTaskId(res.task_id);
      setResumableTaskId(null);
      refreshUsage(activeWs.id, res.task_id);
    } catch (err) {
      setEditingAi(false);
      setError(err?.message || 'Could not resume agent task.');
    }
  };

  const handleApplyChanges = async () => {
    if (!activeWs) return;
    setApplying(true);
    setError('');
    try {
      const delPaths = Object.entries(approvedDeletes)
        .filter(([, ok]) => ok)
        .map(([p]) => p);
      const res = await api.applyWorkspaceChanges(activeWs.id, delPaths, true);
      setActiveWs(res.workspace);
      setShowReviewPanel(false);
      setApprovedDeletes({});
      if (activeFile) {
        try {
          const refreshed = await api.getWorkspaceFile(activeWs.id, activeFile.path);
          setActiveFile(refreshed);
          setDraftContent(refreshed.content || '');
          setEditorTab('code');
        } catch {
          setActiveFile(null);
        }
      }
      setNotice(res.message);
    } catch (err) {
      setError(err?.message || 'Could not apply changes.');
    } finally {
      setApplying(false);
    }
  };

  const handleRejectChanges = async () => {
    if (!activeWs) return;
    setError('');
    try {
      const res = await api.rejectWorkspaceChanges(activeWs.id);
      setActiveWs(res.workspace);
      setShowReviewPanel(false);
      setApprovedDeletes({});
      if (activeFile) {
        try {
          const refreshed = await api.getWorkspaceFile(activeWs.id, activeFile.path);
          setActiveFile(refreshed);
          setDraftContent(refreshed.content || '');
          setEditorTab('code');
        } catch {
          setActiveFile(null);
        }
      }
      setNotice(res.message);
    } catch (err) {
      setError(err?.message || 'Could not reject changes.');
    }
  };

  const handleUndoChanges = async () => {
    if (!activeWs) return;
    setError('');
    try {
      const res = await api.undoWorkspaceChanges(activeWs.id);
      setActiveWs(res.workspace);
      if (activeFile) {
        try {
          const refreshed = await api.getWorkspaceFile(activeWs.id, activeFile.path);
          setActiveFile(refreshed);
          setDraftContent(refreshed.content || '');
          setEditorTab('code');
        } catch {
          setActiveFile(null);
        }
      }
      setNotice(res.message);
    } catch (err) {
      setError(err?.message || 'Nothing to undo.');
    }
  };

  const handleVerify = async () => {
    if (!activeWs) return;
    setVerifying(true);
    setError('');
    try {
      const res = await api.verifyWorkspace(activeWs.id, false);
      setActiveWs(res.workspace);
      setNotice(res.message);
    } catch (err) {
      setError(err?.message || 'Verification failed.');
    } finally {
      setVerifying(false);
    }
  };

  const filteredFiles = useMemo(() => {
    const all = activeWs?.files || [];
    const q = fileQuery.trim().toLowerCase();
    if (!q) return all;
    return all.filter((f) => f.path.toLowerCase().includes(q));
  }, [activeWs?.files, fileQuery]);

  const fileTree = useMemo(() => buildFileTree(filteredFiles), [filteredFiles]);

  const pendingStaged =
    activeWs?.staged_changes?.status === 'pending' ? activeWs.staged_changes : null;

  // Selector / Landing view
  if (!activeWs) {
    return (
      <div className="h-full overflow-y-auto bg-slate-50/60 dark:bg-slate-950 p-6 lg:p-10">
        <div className="mx-auto max-w-5xl space-y-6">
          <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
            <div>
              <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white flex items-center gap-2.5">
                <Code2 className="h-6 w-6 text-violet-600 dark:text-violet-400" />
                Code Workspace
              </h1>
              <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
                Upload an existing project folder or ZIP archive, inspect code, and ask ASCEN Engine to make reviewed multi-file edits.
              </p>
            </div>
            <div className="flex flex-wrap gap-2">
              <input
                ref={folderInputRef}
                type="file"
                webkitdirectory="true"
                directory=""
                multiple
                className="hidden"
                onChange={handleUploadFolder}
              />
              <input
                ref={zipInputRef}
                type="file"
                accept=".zip,application/zip"
                className="hidden"
                onChange={handleUploadZip}
              />
              <button
                type="button"
                disabled={uploading}
                onClick={() => folderInputRef.current?.click()}
                className="inline-flex items-center gap-2 rounded-xl ascen-gradient px-4 py-2.5 text-sm font-semibold text-white shadow-soft disabled:opacity-60"
              >
                {uploading ? <Loader2 className="h-4 w-4 animate-spin" /> : <FolderUp className="h-4 w-4" />}
                Upload Folder
              </button>
              <button
                type="button"
                disabled={uploading}
                onClick={() => zipInputRef.current?.click()}
                className="inline-flex items-center gap-2 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-4 py-2.5 text-sm font-semibold text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800 disabled:opacity-60"
              >
                <Upload className="h-4 w-4" />
                Upload ZIP
              </button>
            </div>
          </div>

          {error && (
            <div role="alert" className="rounded-xl border border-rose-200 dark:border-rose-800/60 bg-rose-50 dark:bg-rose-950/30 px-4 py-3 text-sm text-rose-700 dark:text-rose-300">
              {error}
            </div>
          )}

          <div className="rounded-2xl border border-sky-200/80 dark:border-violet-800/40 bg-white dark:bg-slate-900 p-4 flex items-start gap-3 text-xs text-slate-600 dark:text-slate-300">
            <ShieldAlert className="h-4 w-4 shrink-0 text-violet-600 dark:text-violet-400 mt-0.5" />
            <div>
              <strong>Safe by default:</strong> `.env`, secret files, `.git`, `node_modules`, `.venv`, caches, executables, and large binaries are automatically excluded and listed for review. AI edits are always staged as diffs first—originals are never overwritten until you click <strong>Apply Changes</strong>.
            </div>
          </div>

          <div
            role="status"
            className={`rounded-2xl border p-4 flex items-start gap-3 text-xs ${
              sandboxStatus?.available
                ? 'border-emerald-200 dark:border-emerald-800/60 bg-emerald-50/70 dark:bg-emerald-950/30 text-emerald-800 dark:text-emerald-200'
                : 'border-amber-200 dark:border-amber-800/60 bg-amber-50/70 dark:bg-amber-950/30 text-amber-900 dark:text-amber-200'
            }`}
          >
            {sandboxStatus?.available ? (
              <CheckCircle2 className="h-4 w-4 shrink-0 mt-0.5" />
            ) : (
              <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
            )}
            <div className="space-y-0.5">
              <div className="font-semibold">
                {sandboxStatus?.available
                  ? `Docker sandbox available${sandboxStatus.server_version ? ` (v${sandboxStatus.server_version})` : ''}`
                  : sandboxError
                  ? 'Verification status unavailable'
                  : 'Static-only verification'}
              </div>
              {sandboxStatus?.available ? (
                <p>
                  Isolated container checks are available when you run Verify (networking disabled by default).
                </p>
              ) : (
                <p>
                  Docker is unavailable on this host, so build, test, and runtime execution have not been performed inside Docker.
                  {sandboxStatus?.reason ? ` ${sandboxStatus.reason}` : ''} Generated code is never executed directly on the host machine.
                </p>
              )}
            </div>
          </div>

          <div>
            <h2 className="mb-3 text-sm font-semibold text-slate-700 dark:text-slate-200">
              Open Existing Workspace
            </h2>
            {loadingList ? (
              <div className="flex items-center gap-2 text-sm text-slate-500 py-8">
                <Loader2 className="h-4 w-4 animate-spin" /> Loading workspaces...
              </div>
            ) : workspaces.length === 0 ? (
              <div className="rounded-2xl border border-dashed border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900/50 p-10 text-center space-y-2">
                <Code2 className="h-8 w-8 mx-auto text-slate-400" />
                <div className="text-sm font-medium text-slate-700 dark:text-slate-200">
                  No project workspaces yet
                </div>
                <p className="text-xs text-slate-500 dark:text-slate-400">
                  Upload a project folder or ZIP archive to start editing with ASCEN Engine.
                </p>
              </div>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                {workspaces.map((ws) => (
                  <div
                    key={ws.id}
                    className="rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 flex flex-col justify-between gap-3 shadow-card hover:border-blue-300 dark:hover:border-violet-600/60 transition-colors"
                  >
                    <div>
                      <div className="flex items-start justify-between gap-2">
                        <div className="font-semibold text-sm text-slate-900 dark:text-white truncate">
                          {ws.name}
                        </div>
                        {ws.has_staged_changes && (
                          <span className="shrink-0 rounded-full bg-amber-100 dark:bg-amber-950/60 px-2 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300">
                            Pending Review
                          </span>
                        )}
                      </div>
                      <div className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                        {ws.file_count} files · {ws.excluded_count} excluded · {ws.architecture}
                      </div>
                      {ws.languages?.length > 0 && (
                        <div className="mt-2 flex flex-wrap gap-1">
                          {ws.languages.slice(0, 5).map((lang) => (
                            <span
                              key={lang}
                              className="rounded-md bg-sky-50 dark:bg-slate-800 px-1.5 py-0.5 text-[10px] font-medium text-blue-700 dark:text-sky-300"
                            >
                              {lang}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                    <div className="flex items-center justify-between pt-2 border-t border-slate-100 dark:border-slate-800">
                      <button
                        type="button"
                        onClick={() => openWorkspace(ws.id)}
                        className="rounded-lg ascen-gradient px-3 py-1.5 text-xs font-semibold text-white"
                      >
                        Open Workspace
                      </button>
                      <button
                        type="button"
                        onClick={() => handleDeleteWorkspace(ws.id)}
                        className="rounded-lg p-1.5 text-slate-400 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/30"
                        aria-label={`Delete workspace ${ws.name}`}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>
    );
  }

  const downloadHref = api.downloadWorkspaceUrl(activeWs.id);
  const verifStages = activeWs.last_verification?.stages;

  return (
    <div className="flex h-full flex-col bg-white dark:bg-slate-950 overflow-hidden">
      {/* Top workspace toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 dark:border-slate-800 px-4 py-2.5 bg-slate-50/70 dark:bg-slate-900/70">
        <div className="flex items-center gap-2.5 min-w-0">
          <button
            type="button"
            onClick={() => {
              setActiveWs(null);
              setActiveFile(null);
              loadList();
            }}
            className="rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1 text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-white dark:hover:bg-slate-800"
          >
            All Workspaces
          </button>
          <span className="truncate font-semibold text-sm text-slate-900 dark:text-white">
            {activeWs.name}
          </span>
          <span className="hidden sm:inline rounded-md bg-sky-50 dark:bg-slate-800 px-2 py-0.5 text-[10px] font-medium text-blue-700 dark:text-sky-300">
            {activeWs.profile?.architecture || 'general'}
          </span>
          <span
            title={
              sandboxStatus?.available
                ? 'Docker sandbox is available for isolated verification.'
                : 'Docker is unavailable. Build, test, and runtime execution have not been performed inside Docker. Generated code is never executed on the host.'
            }
            className={`hidden md:inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[10px] font-semibold ${
              sandboxStatus?.available
                ? 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800/60 dark:bg-emerald-950/40 dark:text-emerald-300'
                : 'border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-800/60 dark:bg-amber-950/40 dark:text-amber-300'
            }`}
          >
            {sandboxStatus?.available ? (
              <CheckCircle2 className="h-3 w-3" />
            ) : (
              <AlertTriangle className="h-3 w-3" />
            )}
            {sandboxStatus?.available
              ? 'Docker available'
              : sandboxError
              ? 'Sandbox status unknown'
              : 'Static-only verification'}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {pendingStaged && (
            <>
              <button
                type="button"
                onClick={() => setShowReviewPanel((v) => !v)}
                className="inline-flex items-center gap-1 rounded-lg bg-amber-100 dark:bg-amber-950/60 px-2.5 py-1.5 text-xs font-semibold text-amber-800 dark:text-amber-300"
              >
                <FileDiff className="h-3.5 w-3.5" />
                Review Changes ({pendingStaged.edits?.length || 0})
              </button>
              <button
                type="button"
                disabled={applying}
                onClick={handleApplyChanges}
                className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 hover:bg-emerald-700 px-2.5 py-1.5 text-xs font-semibold text-white disabled:opacity-60"
              >
                {applying ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
                Apply Changes
              </button>
              <button
                type="button"
                onClick={handleRejectChanges}
                className="inline-flex items-center gap-1 rounded-lg border border-rose-200 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/40 px-2.5 py-1.5 text-xs font-semibold text-rose-700 dark:text-rose-300"
              >
                <X className="h-3.5 w-3.5" />
                Reject Changes
              </button>
            </>
          )}
          {activeWs.can_undo && (
            <button
              type="button"
              onClick={handleUndoChanges}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800"
            >
              <Undo2 className="h-3.5 w-3.5" />
              Undo
            </button>
          )}
          <button
            type="button"
            onClick={() => setShowTerminal((v) => !v)}
            className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors ${
              showTerminal
                ? 'border-sky-400 bg-sky-50 text-sky-700 dark:border-sky-700 dark:bg-sky-950/40 dark:text-sky-300'
                : 'border-slate-200 dark:border-slate-700 text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            <Terminal className="h-3.5 w-3.5" />
            Terminal
          </button>
          <button
            type="button"
            disabled={verifying}
            onClick={handleVerify}
            className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800"
          >
            {verifying ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <CheckCircle2 className="h-3.5 w-3.5" />}
            Verify
          </button>
          <a
            href={downloadHref}
            download
            className="inline-flex items-center gap-1 rounded-lg ascen-gradient px-3 py-1.5 text-xs font-semibold text-white"
          >
            <Download className="h-3.5 w-3.5" />
            Download ZIP
          </a>
        </div>
      </div>

      {(error || notice) && (
        <div
          role={error ? 'alert' : 'status'}
          className={`flex items-center justify-between px-4 py-1.5 text-xs border-b ${
            error
              ? 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/30 dark:text-rose-300 dark:border-rose-900'
              : 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/30 dark:text-emerald-300 dark:border-emerald-900'
          }`}
        >
          <span>{error || notice}</span>
          <button type="button" onClick={() => { setError(''); setNotice(''); }} className="p-0.5">
            <X className="h-3 w-3" />
          </button>
        </div>
      )}

      {/* Three-panel layout */}
      <div className="flex flex-1 flex-col lg:flex-row overflow-hidden">
        {/* LEFT PANEL — Project Explorer */}
        <aside className="w-full lg:w-64 shrink-0 border-b lg:border-b-0 lg:border-r border-slate-200 dark:border-slate-800 flex flex-col max-h-56 lg:max-h-full overflow-hidden bg-slate-50/40 dark:bg-slate-950">
          <div className="p-2.5 border-b border-slate-200 dark:border-slate-800">
            <div className="relative">
              <Search className="h-3.5 w-3.5 text-slate-400 absolute left-2.5 top-2" />
              <input
                type="text"
                value={fileQuery}
                onChange={(e) => setFileQuery(e.target.value)}
                placeholder="Search files..."
                className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 pl-8 pr-2 py-1 text-xs text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-violet-500/40"
              />
            </div>
          </div>
          <div className="flex-1 overflow-y-auto p-1.5 space-y-0.5">
            <TreeNode
              node={fileTree}
              depth={0}
              expanded={expandedDirs}
              onToggleDir={(p) =>
                setExpandedDirs((prev) => ({ ...prev, [p]: prev[p] === false }))
              }
              activePath={activeFile?.path}
              onSelectFile={selectFile}
            />
            {filteredFiles.length === 0 && (
              <div className="p-3 text-center text-xs text-slate-400">No matching files.</div>
            )}
          </div>
          {activeWs.excluded_files?.length > 0 && (
            <div className="border-t border-slate-200 dark:border-slate-800">
              <button
                type="button"
                onClick={() => setShowExcluded((v) => !v)}
                className="w-full flex items-center justify-between px-3 py-2 text-[11px] font-medium text-amber-700 dark:text-amber-300 hover:bg-amber-50/60 dark:hover:bg-amber-950/20"
              >
                <span className="flex items-center gap-1.5">
                  <AlertTriangle className="h-3 w-3" />
                  Excluded ({activeWs.excluded_files.length})
                </span>
                {showExcluded ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
              </button>
              {showExcluded && (
                <div className="max-h-32 overflow-y-auto px-3 pb-2 space-y-1 text-[10px]">
                  {activeWs.excluded_files.map((ex, i) => (
                    <div key={`${ex.path}-${i}`} className="text-slate-500 dark:text-slate-400">
                      <span className="font-mono text-slate-700 dark:text-slate-200">{ex.path}</span>
                      {' — '}
                      {ex.reason}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </aside>

        {/* CENTER PANEL — File Editor & Diff Viewer */}
        <section className="flex-1 flex flex-col min-w-0 min-h-[260px] overflow-hidden border-b lg:border-b-0 lg:border-r border-slate-200 dark:border-slate-800">
          {showReviewPanel && pendingStaged && (
            <div className="border-b border-amber-200 dark:border-amber-800/50 bg-amber-50/60 dark:bg-amber-950/20 p-3 space-y-2 max-h-44 overflow-y-auto">
              <div className="flex items-center justify-between">
                <div className="text-xs font-semibold text-amber-900 dark:text-amber-200">
                  Staged Changes Review — {pendingStaged.edits?.length || 0} file(s)
                </div>
                <button type="button" onClick={() => setShowReviewPanel(false)} className="text-amber-700 dark:text-amber-300">
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
              <div className="text-[11px] text-amber-800/90 dark:text-amber-200/80">
                {pendingStaged.summary}
              </div>
              <div className="flex flex-wrap gap-1.5">
                {(pendingStaged.edits || []).map((ed) => {
                  const badge = stageBadge(ed.action);
                  return (
                    <div key={ed.path} className="inline-flex items-center gap-1.5 rounded-lg bg-white dark:bg-slate-900 border border-amber-200/80 dark:border-amber-800/60 px-2 py-1 text-[11px]">
                      {ed.action === 'delete' && (
                        <input
                          type="checkbox"
                          checked={Boolean(approvedDeletes[ed.path])}
                          onChange={(e) =>
                            setApprovedDeletes((prev) => ({ ...prev, [ed.path]: e.target.checked }))
                          }
                          aria-label={`Approve deletion of ${ed.path}`}
                        />
                      )}
                      {badge && <span className={`rounded px-1 text-[9px] font-bold ${badge.cls}`}>{badge.label}</span>}
                      <button
                        type="button"
                        onClick={() => selectFile(ed.path)}
                        className="font-mono hover:underline text-slate-800 dark:text-slate-100"
                      >
                        {ed.path}
                      </button>
                      <button
                        type="button"
                        disabled={applyingFile === ed.path}
                        onClick={() => handleApplySingleFile(ed.path, ed.action === 'delete')}
                        title={`Accept ${ed.path}`}
                        className="rounded px-1 py-0.5 text-[9px] font-bold bg-emerald-100 text-emerald-700 hover:bg-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 disabled:opacity-50"
                      >
                        Accept
                      </button>
                      <button
                        type="button"
                        disabled={applyingFile === ed.path}
                        onClick={() => handleRejectSingleFile(ed.path)}
                        title={`Reject ${ed.path}`}
                        className="rounded px-1 py-0.5 text-[9px] font-bold bg-rose-100 text-rose-700 hover:bg-rose-200 dark:bg-rose-950/60 dark:text-rose-300 disabled:opacity-50"
                      >
                        Reject
                      </button>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {openTabs.length > 0 && (
            <div className="flex items-center gap-0.5 overflow-x-auto border-b border-slate-200 dark:border-slate-800 bg-slate-100/70 dark:bg-slate-900/90 px-2 pt-1">
              {openTabs.map((t) => {
                const isAct = activeFile?.path === t.path;
                const fileName = t.path.split('/').pop();
                return (
                  <div
                    key={t.path}
                    onClick={() => selectFile(t.path)}
                    title={t.path}
                    className={`group flex items-center gap-1.5 rounded-t-lg border border-b-0 px-2.5 py-1 text-[11px] font-mono cursor-pointer shrink-0 ${
                      isAct
                        ? 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 text-slate-900 dark:text-white font-semibold'
                        : 'border-transparent text-slate-500 dark:text-slate-400 hover:bg-white/60 dark:hover:bg-slate-800/60'
                    }`}
                  >
                    <span>{fileName}</span>
                    {t.dirty && <span className="h-1.5 w-1.5 rounded-full bg-amber-500" title="Unsaved changes" />}
                    <button
                      type="button"
                      onClick={(e) => handleCloseTab(t.path, e)}
                      className="rounded p-0.5 opacity-60 hover:opacity-100 hover:bg-slate-200 dark:hover:bg-slate-700"
                      aria-label={`Close ${fileName}`}
                    >
                      <X className="h-2.5 w-2.5" />
                    </button>
                  </div>
                );
              })}
            </div>
          )}

          {activeFile ? (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 dark:border-slate-800 px-3 py-1.5 bg-slate-50 dark:bg-slate-900">
                <div className="flex items-center gap-2 min-w-0">
                  <span className="font-mono text-xs font-semibold text-slate-800 dark:text-slate-100 truncate">
                    {activeFile.path}
                  </span>
                  <span className="rounded bg-slate-200/70 dark:bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-600 dark:text-slate-300">
                    {activeFile.language}
                  </span>
                  <button
                    type="button"
                    onClick={() => setShowRelated((v) => !v)}
                    className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-800"
                    title="Show related imports and dependents"
                  >
                    <GitBranch className="h-3 w-3" />
                    Deps ({(relatedInfo?.imports?.length || 0) + (relatedInfo?.imported_by?.length || 0)})
                  </button>
                </div>
                <div className="flex flex-wrap items-center gap-1">
                  {activeFile.staged_action && (
                    <>
                      <button
                        type="button"
                        onClick={() => handleApplySingleFile(activeFile.path, activeFile.staged_action === 'delete')}
                        disabled={applyingFile === activeFile.path}
                        className="rounded-md bg-emerald-600 hover:bg-emerald-700 px-2 py-1 text-[10px] font-semibold text-white disabled:opacity-50"
                      >
                        Accept File
                      </button>
                      <button
                        type="button"
                        onClick={() => handleRejectSingleFile(activeFile.path)}
                        disabled={applyingFile === activeFile.path}
                        className="rounded-md border border-rose-300 bg-rose-50 hover:bg-rose-100 dark:border-rose-800 dark:bg-rose-950/40 px-2 py-1 text-[10px] font-semibold text-rose-700 dark:text-rose-300 disabled:opacity-50"
                      >
                        Reject File
                      </button>
                      <button
                        type="button"
                        onClick={() => setEditorTab('diff')}
                        className={`rounded-md px-2 py-1 text-[11px] font-medium ${editorTab === 'diff' ? 'bg-violet-600 text-white' : 'text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-800'}`}
                      >
                        Diff
                      </button>
                    </>
                  )}
                  <button
                    type="button"
                    onClick={() => setEditorTab('code')}
                    className={`rounded-md px-2 py-1 text-[11px] font-medium ${editorTab === 'code' ? 'bg-violet-600 text-white' : 'text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-800'}`}
                  >
                    {activeFile.staged_action ? 'Edited' : 'Code'}
                  </button>
                  {activeFile.staged_action && (
                    <button
                      type="button"
                      onClick={() => setEditorTab('original')}
                      className={`rounded-md px-2 py-1 text-[11px] font-medium ${editorTab === 'original' ? 'bg-violet-600 text-white' : 'text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-800'}`}
                    >
                      Original
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => setEditorTab('edit')}
                    className={`rounded-md px-2 py-1 text-[11px] font-medium ${editorTab === 'edit' ? 'bg-violet-600 text-white' : 'text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-800'}`}
                  >
                    Edit
                  </button>
                  {editorTab === 'edit' && (
                    <button
                      type="button"
                      disabled={savingFile}
                      onClick={handleSaveFile}
                      className="inline-flex items-center gap-1 rounded-md bg-emerald-600 px-2.5 py-1 text-[11px] font-semibold text-white"
                    >
                      {savingFile ? <Loader2 className="h-3 w-3 animate-spin" /> : <Save className="h-3 w-3" />}
                      Save
                    </button>
                  )}
                </div>
              </div>
              {showRelated && relatedInfo && (
                <div className="flex flex-wrap gap-3 border-b border-slate-200 dark:border-slate-800 bg-sky-50/40 dark:bg-slate-900/60 px-3 py-1.5 text-[10px]">
                  <div>
                    <span className="font-semibold text-slate-600 dark:text-slate-300">Imports: </span>
                    {relatedInfo.imports?.length ? (
                      relatedInfo.imports.map((p) => (
                        <button key={p} type="button" onClick={() => selectFile(p)} className="mr-1.5 font-mono text-blue-700 dark:text-sky-300 hover:underline">
                          {p}
                        </button>
                      ))
                    ) : <span className="text-slate-400">none</span>}
                  </div>
                  <div>
                    <span className="font-semibold text-slate-600 dark:text-slate-300">Used by: </span>
                    {relatedInfo.imported_by?.length ? (
                      relatedInfo.imported_by.map((p) => (
                        <button key={p} type="button" onClick={() => selectFile(p)} className="mr-1.5 font-mono text-violet-700 dark:text-violet-300 hover:underline">
                          {p}
                        </button>
                      ))
                    ) : <span className="text-slate-400">none</span>}
                  </div>
                </div>
              )}
              <div className="flex-1 min-h-0 overflow-hidden">
                {editorTab === 'diff' && (
                  <MonacoCodeEditor
                    mode="diff"
                    language={activeFile.language}
                    original={activeFile.content || ''}
                    modified={activeFile.staged_content ?? activeFile.content ?? ''}
                  />
                )}
                {editorTab === 'code' && (
                  <MonacoCodeEditor
                    mode="code"
                    language={activeFile.language}
                    readOnly
                    value={
                      activeFile.staged_action && activeFile.staged_content !== null
                        ? activeFile.staged_content
                        : activeFile.content
                    }
                  />
                )}
                {editorTab === 'original' && (
                  <MonacoCodeEditor
                    mode="code"
                    language={activeFile.language}
                    readOnly
                    value={activeFile.content || ''}
                  />
                )}
                {editorTab === 'edit' && (
                  <MonacoCodeEditor
                    mode="code"
                    language={activeFile.language}
                    value={draftContent}
                    onChange={handleDraftChange}
                    onSave={handleSaveFile}
                  />
                )}
              </div>
            </>
          ) : (
            <div className="flex flex-1 flex-col items-center justify-center p-6 text-center text-slate-400 space-y-2">
              <FileCode2 className="h-8 w-8" />
              <div className="text-sm font-medium text-slate-600 dark:text-slate-300">
                Select a file from Project Explorer
              </div>
              <p className="text-xs max-w-xs">
                Inspect source files in Monaco, compare original vs. staged edits, or ask the AI Agent on the right to modify multiple files.
              </p>
            </div>
          )}
          {showTerminal && (
            <TerminalPane
              workspaceId={activeWs.id}
              liveTaskEvent={liveTaskEvent}
              onExplainError={(errText) => handleAiQuickAction('explain_error', errText)}
            />
          )}
        </section>

        {/* RIGHT PANEL — AI Agent */}
        <aside className="w-full lg:w-96 shrink-0 flex flex-col overflow-hidden bg-white dark:bg-slate-950 max-h-80 lg:max-h-full">
          <div className="border-b border-slate-200 dark:border-slate-800 px-3.5 py-2.5 space-y-2 bg-slate-50/50 dark:bg-slate-900/50">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
                <Sparkles className="h-3.5 w-3.5 text-violet-600 dark:text-violet-400" />
                AI Editing Agent
              </div>
              {activeWs.versions?.length > 0 && (
                <span className="inline-flex items-center gap-1 text-[10px] text-slate-500">
                  <History className="h-3 w-3" /> {activeWs.versions.length} versions
                </span>
              )}
            </div>
            {verifStages && (
              <div className="flex flex-wrap gap-1">
                {[
                  ['Static', verifStages.static],
                  ['Deps', verifStages.dependencies],
                  ['Build', verifStages.build],
                  ['Tests', verifStages.tests],
                  ['Runtime', verifStages.runtime],
                ].map(([label, val]) => (
                  <span key={label} className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold ${verifyBadgeCls(val)}`}>
                    {label}: {val}
                  </span>
                ))}
              </div>
            )}
            {agentUsage && (
              <div className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-950 px-2.5 py-1.5 text-[10px] text-slate-600 dark:text-slate-300 flex flex-wrap items-center justify-between gap-1">
                <span>
                  Task: <strong>{(agentUsage.task?.total_tokens || 0).toLocaleString()}</strong>/{(agentUsage.limits?.max_task_tokens || 120000).toLocaleString()} tok · {agentUsage.task?.turn_count || 0}/{agentUsage.limits?.max_turns_per_task || 12} turns
                </span>
                <span>
                  Today: <strong>{(agentUsage.daily_tokens_used || 0).toLocaleString()}</strong>/{(agentUsage.limits?.max_user_daily_tokens || 500000).toLocaleString()}
                </span>
              </div>
            )}
            {agentPlan.length > 0 && (
              <div className="space-y-1 text-[10px]">
                {agentPlan.map((step) => (
                  <div key={step.key} className="flex items-center gap-1.5 text-slate-600 dark:text-slate-300">
                    <span className={`h-1.5 w-1.5 rounded-full shrink-0 ${step.status === 'completed' ? 'bg-emerald-500' : step.status === 'running' ? 'bg-violet-500 animate-pulse' : 'bg-slate-300 dark:bg-slate-700'}`} />
                    <span className="truncate">{step.title}</span>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="flex-1 overflow-y-auto p-3 space-y-3">
            {(activeWs.conversation_history || []).map((msg, idx) => (
              <div
                key={idx}
                className={`rounded-2xl px-3.5 py-2.5 text-xs leading-relaxed ${
                  msg.role === 'user'
                    ? 'ml-6 ascen-gradient text-white'
                    : 'mr-2 border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-900 text-slate-800 dark:text-slate-100'
                }`}
              >
                <div className="whitespace-pre-wrap">{msg.content}</div>
                {msg.analyzed_files?.length > 0 && (
                  <div className="mt-1.5 text-[10px] opacity-75">
                    Analyzed: {msg.analyzed_files.slice(0, 6).join(', ')}
                  </div>
                )}
                {msg.changed_files?.length > 0 && (
                  <div className="mt-1.5 flex flex-wrap gap-1">
                    {msg.changed_files.map((fp) => (
                      <button
                        key={fp}
                        type="button"
                        onClick={() => selectFile(fp)}
                        className="rounded bg-white/80 dark:bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-blue-700 dark:text-sky-300 hover:underline"
                      >
                        {fp}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            ))}
            {editingAi && (
              <div className="space-y-2 rounded-2xl border border-violet-200 dark:border-violet-800/50 bg-violet-50/70 dark:bg-violet-950/30 px-3.5 py-2.5 text-xs text-violet-700 dark:text-violet-300">
                <div className="flex items-center justify-between gap-2">
                  <span className="flex items-center gap-2">
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    Agent working…
                  </span>
                  {activeAgentTaskId && (
                    <button
                      type="button"
                      onClick={handleCancelAgent}
                      className="rounded-md bg-rose-600 hover:bg-rose-700 px-2 py-0.5 text-[10px] font-semibold text-white"
                    >
                      Stop
                    </button>
                  )}
                </div>
                {agentEvents.length > 0 && (
                  <div className="space-y-0.5 text-[10px] max-h-24 overflow-y-auto opacity-90">
                    {agentEvents.slice(-5).map((ev, i) => (
                      <div key={i} className="truncate">{ev.text}</div>
                    ))}
                  </div>
                )}
              </div>
            )}
            {!editingAi && resumableTaskId && (
              <div className="flex items-center justify-between rounded-xl border border-amber-200 dark:border-amber-800/60 bg-amber-50/70 dark:bg-amber-950/30 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200">
                <span>Interrupted run can resume from checkpoint.</span>
                <button
                  type="button"
                  onClick={handleResumeAgent}
                  className="inline-flex items-center gap-1 rounded-md bg-amber-600 hover:bg-amber-700 px-2 py-0.5 text-[10px] font-semibold text-white"
                >
                  <RotateCcw className="h-3 w-3" /> Resume
                </button>
              </div>
            )}
            <div ref={chatEndRef} />
          </div>

          <form
            onSubmit={handleAiEdit}
            className="border-t border-slate-200 dark:border-slate-800 p-3 space-y-2 bg-white dark:bg-slate-950"
          >
            <div className="flex flex-wrap items-center gap-1.5">
              {[
                ['explain', 'Explain'],
                ['refactor', 'Refactor'],
                ['fix', 'Fix'],
                ['document', 'Docs'],
                ['improve', 'Improve'],
              ].map(([act, label]) => (
                <button
                  key={act}
                  type="button"
                  disabled={editingAi || !activeFile}
                  onClick={() => handleAiQuickAction(act)}
                  className="rounded-md border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 px-2 py-0.5 text-[10px] font-medium text-slate-600 dark:text-slate-300 hover:bg-violet-50 hover:text-violet-700 dark:hover:bg-violet-950/40 dark:hover:text-violet-300 disabled:opacity-40"
                >
                  {label}
                </button>
              ))}
              {activeFile && !attachedPaths.includes(activeFile.path) && (
                <button
                  type="button"
                  onClick={() => setAttachedPaths((prev) => [...prev, activeFile.path])}
                  className="inline-flex items-center gap-1 rounded-md border border-slate-200 dark:border-slate-700 px-2 py-0.5 text-[10px] text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800"
                >
                  <Paperclip className="h-2.5 w-2.5" />
                  Pin {activeFile.path.split('/').pop()}
                </button>
              )}
              {attachedPaths.map((p) => (
                <span key={p} className="inline-flex items-center gap-1 rounded-md bg-sky-50 dark:bg-slate-800 px-2 py-0.5 text-[10px] font-mono text-blue-700 dark:text-sky-300">
                  {p.split('/').pop()}
                  <button
                    type="button"
                    onClick={() => setAttachedPaths((prev) => prev.filter((x) => x !== p))}
                  >
                    <X className="h-2.5 w-2.5" />
                  </button>
                </span>
              ))}
            </div>
            <div className="flex gap-2">
              <textarea
                rows={2}
                value={instruction}
                onChange={(e) => setInstruction(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    handleAiEdit();
                  }
                }}
                placeholder="Ask to add a feature, fix a bug, refactor..."
                className="flex-1 resize-none rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 px-3 py-2 text-xs text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-violet-500/40"
              />
              <button
                type="submit"
                disabled={editingAi || !instruction.trim()}
                className="self-end rounded-xl ascen-gradient p-2.5 text-white shadow-soft disabled:opacity-50"
                aria-label="Send edit instruction"
              >
                {editingAi ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
              </button>
            </div>
          </form>
        </aside>
      </div>
    </div>
  );
}
