import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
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
  FilePlus2,
  Folder,
  FolderOpen,
  FolderUp,
  GitBranch,
  History,
  Info,
  Layers,
  Loader2,
  MessageSquarePlus,
  PanelLeft,
  PanelRight,
  Paperclip,
  Pencil,
  Plus,
  RotateCcw,
  Save,
  ScrollText,
  Search,
  Send,
  ShieldAlert,
  Sparkles,
  Trash2,
  Undo2,
  Upload,
  X,
} from 'lucide-react';
import { api } from '../services/api';
import MonacoCodeEditor from '../components/MonacoCodeEditor';
import InlineChangeCard from '../components/InlineChangeCard';
import WorkspaceAgentMessage from '../components/WorkspaceAgentMessage';

const UniversalProjectPanel = lazy(() => import('../components/UniversalProjectPanel'));
const ChangesReviewPanel = lazy(() => import('../components/ChangesReviewPanel'));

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

function TreeNode({ node, depth, expanded, onToggleDir, activePath, onSelectFile, onRenameFile, onDeleteFile }) {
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
              onRenameFile={onRenameFile}
              onDeleteFile={onDeleteFile}
            />
          )}
        </div>
      );
    }

    const badge = stageBadge(item.meta?.staged_action);
    const active = activePath === item.path;
    return (
      <div
        key={item.path}
        style={{ paddingLeft: `${depth * 12 + 24}px` }}
        className={`group w-full flex items-center justify-between gap-1 rounded-lg py-1 pr-1.5 text-left text-xs transition-colors ${
          active
            ? 'bg-sky-50 text-blue-700 dark:bg-violet-950/50 dark:text-violet-200 font-semibold'
            : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800/70'
        }`}
      >
        <button
          type="button"
          onClick={() => onSelectFile(item.path)}
          className="flex flex-1 items-center gap-1.5 min-w-0 text-left"
        >
          <FileCode2 className="h-3.5 w-3.5 shrink-0 text-slate-400" />
          <span className="truncate">{item.name}</span>
        </button>
        <span className="flex items-center gap-0.5 shrink-0">
          {badge && (
            <span className={`rounded px-1 text-[10px] font-bold ${badge.cls}`}>
              {badge.label}
            </span>
          )}
          {onRenameFile && item.meta?.staged_action !== 'create' && (
            <button
              type="button"
              onClick={(e) => { e.stopPropagation(); onRenameFile(item.path); }}
              title={`Rename ${item.path}`}
              className="hidden group-hover:inline-flex rounded p-0.5 text-slate-400 hover:text-blue-600 hover:bg-slate-200 dark:hover:bg-slate-700"
              aria-label={`Rename ${item.name}`}
            >
              <Pencil className="h-2.5 w-2.5" />
            </button>
          )}
          {onDeleteFile && item.meta?.staged_action !== 'create' && (
            <button
              type="button"
              onClick={(e) => { e.stopPropagation(); onDeleteFile(item.path); }}
              title={`Delete ${item.path}`}
              className="hidden group-hover:inline-flex rounded p-0.5 text-slate-400 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/40"
              aria-label={`Delete ${item.name}`}
            >
              <Trash2 className="h-2.5 w-2.5" />
            </button>
          )}
        </span>
      </div>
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
  const [explorerTab, setExplorerTab] = useState('files'); // files | search | info
  const [globalQuery, setGlobalQuery] = useState('');
  const [globalGlob, setGlobalGlob] = useState('');
  const [globalResults, setGlobalResults] = useState(null);
  const [searchingGlobal, setSearchingGlobal] = useState(false);
  const [wsSummary, setWsSummary] = useState(null);
  const [expandedDirs, setExpandedDirs] = useState({});
  const [showExcluded, setShowExcluded] = useState(false);

  const [activeFile, setActiveFile] = useState(null);
  const [openTabs, setOpenTabs] = useState([]); // [{ path, dirty }]
  const [draftsByPath, setDraftsByPath] = useState({});
  const [editorTab, setEditorTab] = useState('code'); // code | diff | original | edit
  const [draftContent, setDraftContent] = useState('');
  const [revealLine, setRevealLine] = useState(null);
  const [savingFile, setSavingFile] = useState(false);
  const [showBottomPanel, setShowBottomPanel] = useState(false);
  const [bottomTab, setBottomTab] = useState('universal'); // universal | problems | logs | history
  const [showRelated, setShowRelated] = useState(false);
  const [relatedInfo, setRelatedInfo] = useState(null);
  const [applyingFile, setApplyingFile] = useState(null);
  const [showRuns, setShowRuns] = useState(false);
  const [pastRuns, setPastRuns] = useState([]);
  const [showTrace, setShowTrace] = useState(false);
  const [addingFiles, setAddingFiles] = useState(false);
  const [showNewFileInput, setShowNewFileInput] = useState(false);
  const [newFilePath, setNewFilePath] = useState('');

  const [instruction, setInstruction] = useState('');
  const [attachedPaths, setAttachedPaths] = useState([]);
  const [editingAi, setEditingAi] = useState(false);
  const [applying, setApplying] = useState(false);
  const [approvedDeletes, setApprovedDeletes] = useState({});
  const [showReviewPanel, setShowReviewPanel] = useState(false);
  const [gitStatus, setGitStatus] = useState(null);
  const [selectedChangePath, setSelectedChangePath] = useState(null);
  const [centerMode, setCenterMode] = useState('chat'); // 'chat' | 'editor'
  const [mobilePane, setMobilePane] = useState('chat'); // 'explorer' | 'chat' | 'editor' | 'changes'
  const [showExplorer, setShowExplorer] = useState(() => {
    try {
      const v = sessionStorage.getItem('ascen_cw_show_explorer');
      return v === null ? true : v === '1';
    } catch {
      return true;
    }
  });
  const [showChangesPanel, setShowChangesPanel] = useState(() => {
    try {
      const v = sessionStorage.getItem('ascen_cw_show_changes');
      return v === null ? true : v === '1';
    } catch {
      return true;
    }
  });
  const [leftWidthPct, setLeftWidthPct] = useState(() => {
    try {
      const n = Number(sessionStorage.getItem('ascen_cw_left_pct'));
      return Number.isFinite(n) && n >= 14 && n <= 38 ? n : 20;
    } catch {
      return 20;
    }
  });
  const [rightWidthPct, setRightWidthPct] = useState(() => {
    try {
      const n = Number(sessionStorage.getItem('ascen_cw_right_pct'));
      return Number.isFinite(n) && n >= 22 && n <= 60 ? n : 40;
    } catch {
      return 40;
    }
  });
  const layoutRef = useRef(null);
  const [sandboxStatus, setSandboxStatus] = useState(null);
  const [sandboxError, setSandboxError] = useState(false);
  const [activeAgentTaskId, setActiveAgentTaskId] = useState(null);
  const [resumableTaskId, setResumableTaskId] = useState(null);
  const [agentPlan, setAgentPlan] = useState([]);
  const [agentEvents, setAgentEvents] = useState([]);
  const [agentUsage, setAgentUsage] = useState(null);

  const folderInputRef = useRef(null);
  const zipInputRef = useRef(null);
  const extraFilesInputRef = useRef(null);
  const chatEndRef = useRef(null);
  const lastHandledEventRef = useRef(null);

  useEffect(() => {
    try {
      sessionStorage.setItem('ascen_cw_show_explorer', showExplorer ? '1' : '0');
      sessionStorage.setItem('ascen_cw_show_changes', showChangesPanel ? '1' : '0');
      sessionStorage.setItem('ascen_cw_left_pct', String(leftWidthPct));
      sessionStorage.setItem('ascen_cw_right_pct', String(rightWidthPct));
    } catch {
      // ignore storage errors
    }
  }, [showExplorer, showChangesPanel, leftWidthPct, rightWidthPct]);

  const startPanelResize = useCallback((side, e) => {
    e.preventDefault();
    const container = layoutRef.current;
    if (!container) return;
    const rect = container.getBoundingClientRect();
    if (!rect.width) return;
    const onMove = (ev) => {
      const relPct = ((ev.clientX - rect.left) / rect.width) * 100;
      if (side === 'left') {
        setLeftWidthPct(Math.max(14, Math.min(38, Math.round(relPct))));
      } else {
        setRightWidthPct(Math.max(22, Math.min(60, Math.round(100 - relPct))));
      }
    };
    const onUp = () => {
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
    };
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
  }, []);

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

  // Consume live Phase 2 WebSocket agent events scoped to the open workspace.
  // Depend on activeWsId (primitive) + deduplicate via lastHandledEventRef so
  // calling setActiveWs(detail) can NEVER re-trigger the same event in a loop.
  const activeWsId = activeWs?.id || null;
  useEffect(() => {
    if (!liveTaskEvent || !activeWsId) return;
    if (lastHandledEventRef.current === liveTaskEvent) return;
    const { event, data } = liveTaskEvent;
    if (!data || data.workspace_id !== activeWsId) return;
    lastHandledEventRef.current = liveTaskEvent;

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
      api.getWorkspace(activeWsId).then((detail) => {
        setActiveWs(detail);
        if (detail.staged_changes?.status === 'pending') {
          setShowReviewPanel(true);
          const firstPath = data.first_changed_path || detail.staged_changes?.edits?.[0]?.path;
          if (firstPath) {
            api.getWorkspaceFile(activeWsId, firstPath).then((fData) => {
              setActiveFile(fData);
              setOpenTabs((prev) =>
                prev.some((t) => t.path === fData.path) ? prev : [...prev, { path: fData.path, dirty: false }]
              );
              setDraftContent(fData.content || '');
              setEditorTab(fData.staged_action ? 'diff' : 'code');
            }).catch(() => {});
          }
        }
      }).catch(() => {});
    } else if (event === 'agent_completed') {
      setEditingAi(false);
      setActiveAgentTaskId(null);
      setResumableTaskId(null);
      api.listWorkspaceAgentRuns(activeWsId).then((r) => setPastRuns(r?.runs || [])).catch(() => {});
      api.getWorkspaceSummary(activeWsId).then(setWsSummary).catch(() => {});
      api.getWorkspace(activeWsId).then((detail) => {
        setActiveWs(detail);
        if (detail.staged_changes?.status === 'pending') {
          setShowReviewPanel(true);
          const firstPath = data.first_changed_path || detail.staged_changes?.edits?.[0]?.path;
          if (firstPath) {
            api.getWorkspaceFile(activeWsId, firstPath).then((fData) => {
              setActiveFile(fData);
              setOpenTabs((prev) =>
                prev.some((t) => t.path === fData.path) ? prev : [...prev, { path: fData.path, dirty: false }]
              );
              setDraftContent(fData.content || '');
              setEditorTab(fData.staged_action ? 'diff' : 'code');
            }).catch(() => {});
          }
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
      api.listWorkspaceAgentRuns(activeWsId).then((r) => setPastRuns(r?.runs || [])).catch(() => {});
      api.getWorkspace(activeWsId).then(setActiveWs).catch(() => {});
    } else if (event === 'agent_error') {
      setEditingAi(false);
      setActiveAgentTaskId(null);
      setResumableTaskId(data.task_id || null);
      setError(data.message || 'Agent run failed.');
      api.listWorkspaceAgentRuns(activeWsId).then((r) => setPastRuns(r?.runs || [])).catch(() => {});
      api.getWorkspace(activeWsId).then(setActiveWs).catch(() => {});
    }
  }, [liveTaskEvent, activeWsId]);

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
      setExplorerTab('files');
      setGlobalResults(null);
      setShowRuns(false);
      setGitStatus(null);
      setSelectedChangePath(null);
      setCenterMode('chat');
      refreshUsage(wsId);
      api.getWorkspaceSummary(wsId).then(setWsSummary).catch(() => setWsSummary(null));
      api.getWorkspaceGitStatus(wsId).then(setGitStatus).catch(() => setGitStatus(null));
      api.listWorkspaceAgentRuns(wsId).then((r) => setPastRuns(r?.runs || [])).catch(() => setPastRuns([]));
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
    async (filePath, line = null) => {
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
        setEditorTab(line ? 'code' : (fData.staged_action ? 'diff' : 'code'));
        setCenterMode('editor');
        setMobilePane('editor');
        if (line) {
          setRevealLine({ line, nonce: Date.now() });
        }
        api.getWorkspaceRelated(activeWs.id, fData.path).then(setRelatedInfo).catch(() => setRelatedInfo(null));
      } catch (err) {
        setError(err?.message || 'Could not read file.');
      }
    },
    [activeWs, draftsByPath]
  );

  const handleGlobalSearch = async (e) => {
    e?.preventDefault();
    if (!activeWs || !globalQuery.trim()) return;
    setSearchingGlobal(true);
    setError('');
    try {
      const res = await api.searchWorkspaceCode(activeWs.id, globalQuery.trim(), globalGlob.trim());
      setGlobalResults(res);
    } catch (err) {
      setError(err?.message || 'Global code search failed.');
    } finally {
      setSearchingGlobal(false);
    }
  };

  const handleCreateNewFile = async (e) => {
    e?.preventDefault();
    const rel = newFilePath.trim().replace(/^\/+/, '');
    if (!activeWs || !rel) return;
    setError('');
    try {
      const created = await api.saveWorkspaceFile(activeWs.id, {
        path: rel,
        content: '',
        summary: `Created ${rel}`,
      });
      const detail = await api.getWorkspace(activeWs.id);
      setActiveWs(detail);
      setNewFilePath('');
      setShowNewFileInput(false);
      setActiveFile(created);
      setOpenTabs((prev) =>
        prev.some((t) => t.path === created.path) ? prev : [...prev, { path: created.path, dirty: false }]
      );
      setDraftContent('');
      setEditorTab('edit');
      setNotice(`Created ${created.path}.`);
    } catch (err) {
      setError(err?.message || 'Could not create file.');
    }
  };

  const handleRenameFile = async (oldPath) => {
    if (!activeWs) return;
    const nextPath = window.prompt('Rename or move file to:', oldPath);
    if (!nextPath || nextPath.trim() === oldPath) return;
    setError('');
    try {
      const detail = await api.renameWorkspaceFile(activeWs.id, oldPath, nextPath.trim());
      setActiveWs(detail);
      clearDraftsAndDirty([oldPath]);
      setOpenTabs((prev) => prev.map((t) => (t.path === oldPath ? { path: nextPath.trim(), dirty: false } : t)));
      if (activeFile?.path === oldPath) {
        const fData = await api.getWorkspaceFile(activeWs.id, nextPath.trim());
        setActiveFile(fData);
        setDraftContent(fData.content || '');
      }
      setNotice(`Renamed ${oldPath} → ${nextPath.trim()}.`);
    } catch (err) {
      setError(err?.message || 'Could not rename file.');
    }
  };

  const handleDeleteFile = async (filePath) => {
    if (!activeWs) return;
    if (!window.confirm(`Delete "${filePath}" from this workspace?`)) return;
    setError('');
    try {
      const detail = await api.deleteWorkspaceFile(activeWs.id, filePath, true);
      setActiveWs(detail);
      clearDraftsAndDirty([filePath]);
      setOpenTabs((prev) => prev.filter((t) => t.path !== filePath));
      if (activeFile?.path === filePath) {
        setActiveFile(null);
        setDraftContent('');
      }
      setNotice(`Deleted ${filePath}.`);
    } catch (err) {
      setError(err?.message || 'Could not delete file.');
    }
  };

  const handleAddExtraFiles = async (e) => {
    const fileList = Array.from(e.target.files || []);
    e.target.value = '';
    if (!activeWs || !fileList.length) return;
    setAddingFiles(true);
    setError('');
    try {
      const res = await api.uploadWorkspaceAdditionalFiles(activeWs.id, fileList, false);
      setActiveWs(res.workspace);
      api.getWorkspaceSummary(activeWs.id).then(setWsSummary).catch(() => {});
      const msg = `Added ${res.added?.length || 0} file(s)` + (res.skipped?.length ? `, skipped ${res.skipped.length}` : '') + '.';
      setNotice(msg);
    } catch (err) {
      setError(err?.message || 'Could not add files.');
    } finally {
      setAddingFiles(false);
    }
  };

  const handleNewWorkspaceChat = async () => {
    if (!activeWs || editingAi) return;
    setError('');
    try {
      const detail = await api.clearWorkspaceChat(activeWs.id);
      setActiveWs(detail);
      setAgentPlan([]);
      setAgentEvents([]);
      setNotice('Started a fresh coding-agent thread. Past runs remain in Runs.');
    } catch (err) {
      setError(err?.message || 'Could not start a new chat thread.');
    }
  };

  const handleToggleRuns = async () => {
    const next = !showRuns;
    setShowRuns(next);
    if (next && activeWs) {
      api.listWorkspaceAgentRuns(activeWs.id).then((r) => setPastRuns(r?.runs || [])).catch(() => {});
    }
  };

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

  const clearDraftsAndDirty = useCallback((paths) => {
    const pathSet = new Set((paths || []).filter(Boolean));
    if (!pathSet.size) return;
    setDraftsByPath((prev) => {
      const next = { ...prev };
      let changed = false;
      for (const p of pathSet) {
        if (Object.prototype.hasOwnProperty.call(next, p)) {
          delete next[p];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
    setOpenTabs((prev) =>
      prev.map((t) => (pathSet.has(t.path) ? { ...t, dirty: false } : t))
    );
  }, []);

  const handleApplySingleFile = async (relPath, isDelete = false, expectedBaseHash = null) => {
    if (!activeWs) return;
    if (isDelete && !approvedDeletes[relPath]) {
      setError(`Check the deletion approval box for ${relPath} before applying.`);
      return;
    }
    setApplyingFile(relPath);
    setError('');
    try {
      const res = await api.applyWorkspaceFileChange(
        activeWs.id,
        relPath,
        Boolean(approvedDeletes[relPath]),
        true,
        expectedBaseHash
      );
      setActiveWs(res.workspace);
      clearDraftsAndDirty([relPath]);
      api.getWorkspaceGitStatus(activeWs.id).then(setGitStatus).catch(() => {});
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
      clearDraftsAndDirty([relPath]);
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
        expected_hash: activeFile.file_hash || null,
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
      const fallbackApplied = (activeWs.staged_changes?.edits || [])
        .filter((e) => e.action !== 'delete' || delPaths.includes(e.path))
        .map((e) => e.path);
      const res = await api.applyWorkspaceChanges(activeWs.id, delPaths, true);
      const appliedPaths = Array.isArray(res.workspace?.staged_changes?.applied_files)
        ? res.workspace.staged_changes.applied_files
        : fallbackApplied;
      setActiveWs(res.workspace);
      clearDraftsAndDirty(appliedPaths);
      setShowReviewPanel(false);
      setApprovedDeletes({});
      if (activeFile && appliedPaths.includes(activeFile.path)) {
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
      const rejectedPaths = (activeWs.staged_changes?.edits || []).map((e) => e.path);
      const res = await api.rejectWorkspaceChanges(activeWs.id);
      setActiveWs(res.workspace);
      clearDraftsAndDirty(rejectedPaths);
      setShowReviewPanel(false);
      setApprovedDeletes({});
      if (activeFile && rejectedPaths.includes(activeFile.path)) {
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
      const hist = res.workspace?.conversation_history || [];
      const lastEntry = hist[hist.length - 1];
      const restoredPaths = Array.isArray(lastEntry?.changed_files)
        ? lastEntry.changed_files
        : [];
      setActiveWs(res.workspace);
      clearDraftsAndDirty(restoredPaths);
      if (activeFile && restoredPaths.includes(activeFile.path)) {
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
            <div role="alert" className="flex items-center justify-between gap-3 rounded-xl border border-rose-200 dark:border-rose-800/60 bg-rose-50 dark:bg-rose-950/30 px-4 py-3 text-sm text-rose-700 dark:text-rose-300">
              <span>{error}</span>
              <button
                type="button"
                onClick={() => {
                  setError('');
                  loadList();
                  loadSandboxStatus();
                }}
                className="shrink-0 rounded-lg border border-rose-300 dark:border-rose-700 bg-white/80 dark:bg-rose-950/60 px-2.5 py-1 text-xs font-semibold hover:bg-rose-100 dark:hover:bg-rose-900/60"
              >
                Retry
              </button>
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
                  Isolated container execution is available in Docker (networking disabled by default).
                </p>
              ) : sandboxError ? (
                <p>
                  Could not reach the sandbox status endpoint right now (for example, after a rate limit or backend restart). Click <strong>Retry</strong> above after a moment. Generated code is never executed directly on the host machine.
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
            onClick={() => setShowExplorer((v) => !v)}
            title="Toggle Project Explorer"
            className={`hidden lg:inline-flex items-center gap-1 rounded-lg border px-2 py-1.5 text-xs font-medium ${
              showExplorer
                ? 'border-sky-400 bg-sky-50 text-sky-700 dark:border-sky-700 dark:bg-sky-950/40 dark:text-sky-300'
                : 'border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            <PanelLeft className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => setShowChangesPanel((v) => !v)}
            title="Toggle Changes Review Panel"
            className={`hidden lg:inline-flex items-center gap-1 rounded-lg border px-2 py-1.5 text-xs font-medium ${
              showChangesPanel
                ? 'border-amber-400 bg-amber-50 text-amber-700 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-300'
                : 'border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            <PanelRight className="h-3.5 w-3.5" />
            {(activeWs.diff_stats?.total_files || 0) > 0 && (
              <span className="font-mono text-[10px]">
                {activeWs.diff_stats.total_files}
              </span>
            )}
          </button>
          <button
            type="button"
            onClick={() => {
              setShowBottomPanel((v) => {
                const next = !v;
                if (next) {
                  setCenterMode('editor');
                  setMobilePane('editor');
                }
                return next;
              });
            }}
            className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors ${
              showBottomPanel
                ? 'border-sky-400 bg-sky-50 text-sky-700 dark:border-sky-700 dark:bg-sky-950/40 dark:text-sky-300'
                : 'border-slate-200 dark:border-slate-700 text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            <Layers className="h-3.5 w-3.5" />
            Panel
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
          <div className="flex items-center gap-1.5">
            {error && activeFile && (
              <button
                type="button"
                onClick={() => {
                  clearDraftsAndDirty([activeFile.path]);
                  selectFile(activeFile.path);
                  setError('');
                }}
                className="rounded border border-rose-300 dark:border-rose-700 bg-white/80 dark:bg-rose-950/60 px-2 py-0.5 text-[10px] font-semibold hover:bg-rose-100 dark:hover:bg-rose-900/60"
              >
                Reload file
              </button>
            )}
            <button type="button" onClick={() => { setError(''); setNotice(''); }} className="p-0.5">
              <X className="h-3 w-3" />
            </button>
          </div>
        </div>
      )}

      {/* Responsive mobile panel switcher */}
      <div className="flex lg:hidden items-center gap-1 border-b border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-900 px-2 py-1 text-[11px] font-semibold">
        {[
          ['explorer', 'Explorer'],
          ['chat', 'AI Chat'],
          ['editor', 'Editor'],
          ['changes', `Changes (${activeWs.diff_stats?.total_files || 0})`],
        ].map(([id, label]) => (
          <button
            key={id}
            type="button"
            onClick={() => {
              setMobilePane(id);
              if (id === 'chat' || id === 'editor') setCenterMode(id);
            }}
            className={`rounded px-2 py-1 ${
              mobilePane === id
                ? 'bg-violet-600 text-white'
                : 'text-slate-600 dark:text-slate-300'
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {/* Three-panel Claude Code-style layout: Explorer (20%) | AI Chat & Editor (40%) | Changes Review (40%) */}
      <div ref={layoutRef} className="flex flex-1 flex-col lg:flex-row overflow-hidden min-h-0">
        {/* LEFT PANEL — Project Explorer (Files | Search | Info) */}
        <aside
          style={{ flexBasis: `${leftWidthPct}%` }}
          className={`${mobilePane === 'explorer' ? 'flex' : 'hidden'} ${showExplorer ? 'lg:flex' : 'lg:hidden'} order-1 w-full lg:w-auto lg:min-w-[180px] lg:max-w-[420px] shrink-0 border-b lg:border-b-0 lg:border-r border-slate-200 dark:border-slate-800 flex-col overflow-hidden bg-slate-50/40 dark:bg-slate-950`}
        >
          <div className="flex items-center justify-between border-b border-slate-200 dark:border-slate-800 px-2 py-1 text-[10px] font-semibold">
            <div className="flex items-center gap-1">
              {[
                ['files', 'Files'],
                ['search', 'Search'],
                ['info', 'Info'],
              ].map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  onClick={() => setExplorerTab(id)}
                  className={`rounded px-2 py-1 ${
                    explorerTab === id
                      ? 'bg-sky-100 text-blue-700 dark:bg-violet-950/60 dark:text-violet-200'
                      : 'text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
            <input
              ref={extraFilesInputRef}
              type="file"
              multiple
              onChange={handleAddExtraFiles}
              className="hidden"
            />
            <div className="flex items-center gap-0.5">
              <button
                type="button"
                onClick={() => { setExplorerTab('files'); setShowNewFileInput((v) => !v); }}
                title="Create new file"
                className="inline-flex items-center rounded px-1 py-1 text-slate-500 hover:bg-slate-200 dark:hover:bg-slate-800 hover:text-slate-800 dark:hover:text-white"
              >
                <Plus className="h-3 w-3" />
              </button>
              <button
                type="button"
                disabled={addingFiles}
                onClick={() => extraFilesInputRef.current?.click()}
                title="Add more files to this workspace"
                className="inline-flex items-center gap-0.5 rounded px-1 py-1 text-slate-500 hover:bg-slate-200 dark:hover:bg-slate-800 hover:text-slate-800 dark:hover:text-white disabled:opacity-50"
              >
                {addingFiles ? <Loader2 className="h-3 w-3 animate-spin" /> : <FilePlus2 className="h-3 w-3" />}
              </button>
            </div>
          </div>

          {explorerTab === 'files' && (
            <>
              {showNewFileInput && (
                <form onSubmit={handleCreateNewFile} className="flex gap-1 p-2 border-b border-slate-200 dark:border-slate-800 bg-sky-50/40 dark:bg-slate-900">
                  <input
                    type="text"
                    value={newFilePath}
                    onChange={(e) => setNewFilePath(e.target.value)}
                    placeholder="path/to/file.py"
                    autoFocus
                    className="flex-1 min-w-0 rounded border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 px-2 py-0.5 text-[11px] font-mono focus:outline-none focus:border-violet-500"
                  />
                  <button type="submit" disabled={!newFilePath.trim()} className="rounded bg-emerald-600 px-2 py-0.5 text-[10px] font-semibold text-white disabled:opacity-50">
                    Add
                  </button>
                </form>
              )}
              <div className="p-2 border-b border-slate-200 dark:border-slate-800">
                <div className="relative">
                  <Search className="h-3.5 w-3.5 text-slate-400 absolute left-2.5 top-1.5" />
                  <input
                    type="text"
                    value={fileQuery}
                    onChange={(e) => setFileQuery(e.target.value)}
                    placeholder="Filter filenames..."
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
                  onRenameFile={handleRenameFile}
                  onDeleteFile={handleDeleteFile}
                />
                {filteredFiles.length === 0 && (
                  <div className="p-3 text-center text-xs text-slate-400">No matching files.</div>
                )}
              </div>
            </>
          )}

          {explorerTab === 'search' && (
            <div className="flex flex-1 flex-col min-h-0">
              <form onSubmit={handleGlobalSearch} className="p-2 space-y-1.5 border-b border-slate-200 dark:border-slate-800">
                <input
                  type="text"
                  value={globalQuery}
                  onChange={(e) => setGlobalQuery(e.target.value)}
                  placeholder="Search across all code..."
                  className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1 text-xs focus:outline-none focus:border-violet-500"
                />
                <div className="flex gap-1">
                  <input
                    type="text"
                    value={globalGlob}
                    onChange={(e) => setGlobalGlob(e.target.value)}
                    placeholder="Glob (e.g. *.py)"
                    className="flex-1 min-w-0 rounded border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-0.5 text-[11px]"
                  />
                  <button
                    type="submit"
                    disabled={searchingGlobal || !globalQuery.trim()}
                    className="rounded bg-sky-600 hover:bg-sky-700 px-2.5 py-0.5 text-[11px] font-semibold text-white disabled:opacity-50"
                  >
                    {searchingGlobal ? <Loader2 className="h-3 w-3 animate-spin" /> : 'Find'}
                  </button>
                </div>
              </form>
              <div className="flex-1 overflow-y-auto p-1.5 space-y-1 text-[11px]">
                {globalResults ? (
                  globalResults.matches?.length ? (
                    globalResults.matches.map((m, i) => (
                      <button
                        key={`${m.path}-${m.line}-${i}`}
                        type="button"
                        onClick={() => selectFile(m.path, m.line)}
                        className="w-full text-left rounded-lg border border-slate-200/70 dark:border-slate-800 bg-white dark:bg-slate-900 px-2 py-1.5 hover:border-violet-400 transition-colors"
                      >
                        <div className="flex items-center justify-between gap-1 font-mono text-[10px] text-blue-700 dark:text-sky-300">
                          <span className="truncate">{m.path}</span>
                          <span className="shrink-0 text-slate-400">:{m.line}</span>
                        </div>
                        <div className="truncate font-mono text-[10px] text-slate-600 dark:text-slate-300 mt-0.5">
                          {m.snippet}
                        </div>
                      </button>
                    ))
                  ) : (
                    <div className="p-3 text-center text-slate-400">No matches found.</div>
                  )
                ) : (
                  <div className="p-3 text-center text-slate-400">Enter text to search all workspace files.</div>
                )}
              </div>
            </div>
          )}

          {explorerTab === 'info' && (
            <div className="flex-1 overflow-y-auto p-2.5 space-y-2.5 text-[11px] text-slate-600 dark:text-slate-300">
              <div className="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
                <Info className="h-3.5 w-3.5 text-violet-500" />
                Project Intelligence
              </div>
              {wsSummary ? (
                <>
                  <div className="text-[10px] leading-relaxed">{wsSummary.summary}</div>
                  <div className="grid grid-cols-2 gap-1.5 text-[10px]">
                    <div className="rounded bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 p-1.5">
                      Files: <strong>{wsSummary.file_count}</strong>
                    </div>
                    <div className="rounded bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 p-1.5">
                      APIs: <strong>{wsSummary.api_endpoint_count}</strong>
                    </div>
                    <div className="rounded bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 p-1.5">
                      Models: <strong>{wsSummary.db_model_count}</strong>
                    </div>
                    <div className="rounded bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 p-1.5">
                      Cycles: <strong>{wsSummary.circular_import_count}</strong>
                    </div>
                  </div>
                  {wsSummary.entry_points?.length > 0 && (
                    <div className="space-y-1">
                      <div className="text-[10px] font-semibold text-slate-500">Entry Points</div>
                      {wsSummary.entry_points.slice(0, 6).map((ep) => (
                        <button
                          key={ep}
                          type="button"
                          onClick={() => selectFile(ep)}
                          className="block w-full truncate text-left font-mono text-[10px] text-blue-700 dark:text-sky-300 hover:underline"
                        >
                          {ep}
                        </button>
                      ))}
                    </div>
                  )}
                </>
              ) : (
                <div className="text-slate-400">Loading summary…</div>
              )}
            </div>
          )}
          {/* Read-only Git & AI Draft Changes indicator inside Explorer */}
          <div className="border-t border-slate-200 dark:border-slate-800 px-3 py-2 text-[10px] space-y-1 bg-slate-50/70 dark:bg-slate-900/50">
            <button
              type="button"
              onClick={() => { setShowChangesPanel(true); setMobilePane('changes'); }}
              className="flex w-full items-center justify-between text-slate-700 dark:text-slate-200 hover:underline"
            >
              <span className="font-semibold">AI Staged Changes</span>
              <span className="inline-flex items-center gap-1 font-mono">
                <span>{activeWs.diff_stats?.total_files || 0}</span>
                <span className="text-emerald-600 dark:text-emerald-400">
                  +{(activeWs.diff_stats?.total_additions || 0).toLocaleString()}
                </span>
                <span className="text-rose-600 dark:text-rose-400">
                  -{(activeWs.diff_stats?.total_deletions || 0).toLocaleString()}
                </span>
              </span>
            </button>
            {gitStatus?.available ? (
              <div className="flex items-center justify-between text-slate-500 dark:text-slate-400 font-mono">
                <span className="inline-flex items-center gap-1 truncate">
                  <GitBranch className="h-2.5 w-2.5 text-sky-500 shrink-0" />
                  {gitStatus.branch || 'HEAD'}
                </span>
                <span>{gitStatus.staged_count}s / {gitStatus.unstaged_count}u</span>
              </div>
            ) : (
              <div className="text-slate-400">No Git repository detected</div>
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

        {/* Drag handle: Explorer ↔ Middle */}
        {showExplorer && (
          <div
            onMouseDown={(e) => startPanelResize('left', e)}
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize Explorer panel"
            className="hidden lg:block order-1 w-1 cursor-col-resize bg-transparent hover:bg-violet-500/50 transition-colors shrink-0"
          />
        )}

        {/* MIDDLE (SWITCHABLE EDITOR) — File Editor & Bottom Drawer */}
        <section
          className={`${mobilePane === 'editor' ? 'flex' : 'hidden'} ${centerMode === 'editor' ? 'lg:flex' : 'lg:hidden'} order-2 flex-1 flex-col min-w-0 min-h-[260px] overflow-hidden border-b lg:border-b-0 lg:border-r border-slate-200 dark:border-slate-800`}
        >
          <div className="hidden lg:flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-100/70 dark:bg-slate-900 px-2.5 py-1 text-[10px] font-semibold">
            <div className="flex items-center gap-1">
              <button
                type="button"
                onClick={() => setCenterMode('chat')}
                className="rounded px-2 py-0.5 text-slate-500 hover:bg-slate-200 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-white"
              >
                ← AI Chat
              </button>
              <span className="rounded bg-white dark:bg-slate-800 px-2 py-0.5 text-slate-800 dark:text-slate-100">
                Editor{activeFile ? `: ${activeFile.path.split('/').pop()}` : ''}
              </span>
            </div>
            <button
              type="button"
              onClick={() => { setShowChangesPanel(true); if (activeFile) setSelectedChangePath(activeFile.path); }}
              className="text-amber-600 dark:text-amber-400 hover:underline"
            >
              Open Changes Review
            </button>
          </div>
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
                    revealLine={revealLine}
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
                    revealLine={revealLine}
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
          {showBottomPanel && (
            <div className="flex flex-col border-t border-slate-200 dark:border-slate-800 shrink-0">
              <div className="flex items-center gap-1 bg-slate-900 px-2.5 py-1 border-b border-slate-800 text-[10px] font-semibold">
                {[
                  ['universal', 'Stacks & Services', Layers],
                  ['problems', `Problems (${(activeWs.last_verification?.issues || []).length})`, AlertTriangle],
                  ['logs', `Logs (${agentEvents.length})`, ScrollText],
                  ['history', `History (${(activeWs.versions || []).length})`, History],
                ].map(([id, label, Icon]) => (
                  <button
                    key={id}
                    type="button"
                    onClick={() => setBottomTab(id)}
                    className={`inline-flex items-center gap-1 rounded px-2 py-0.5 ${
                      bottomTab === id
                        ? 'bg-sky-600/30 text-sky-300 border border-sky-700/60'
                        : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    <Icon className="h-3 w-3" />
                    {label}
                  </button>
                ))}
                <button
                  type="button"
                  onClick={() => setShowBottomPanel(false)}
                  className="ml-auto text-slate-400 hover:text-white p-0.5"
                  aria-label="Close bottom panel"
                >
                  <X className="h-3 w-3" />
                </button>
              </div>
              {bottomTab === 'universal' && (
                <Suspense
                  fallback={
                    <div className="flex h-60 items-center justify-center bg-slate-950 text-xs text-slate-400">
                      <Loader2 className="mr-2 h-4 w-4 animate-spin" /> Loading Stacks &amp; Services…
                    </div>
                  }
                >
                  <UniversalProjectPanel
                    workspaceId={activeWs.id}
                    onOpenFile={(relPath) => selectFile(relPath)}
                  />
                </Suspense>
              )}
              {bottomTab === 'problems' && (
                <div className="h-48 overflow-y-auto bg-slate-950 p-3 text-[11px] font-mono space-y-1.5 text-slate-200">
                  {(activeWs.last_verification?.issues || []).length > 0 ? (
                    activeWs.last_verification.issues.map((iss, i) => (
                      <div key={i} className="rounded border border-amber-900/60 bg-amber-950/30 px-2.5 py-1.5 text-amber-200">
                        {typeof iss === 'string' ? iss : JSON.stringify(iss)}
                      </div>
                    ))
                  ) : (
                    <div className="text-slate-500">
                      No static verification issues recorded.
                    </div>
                  )}
                </div>
              )}
              {bottomTab === 'logs' && (
                <div className="h-48 overflow-y-auto bg-slate-950 p-3 text-[11px] font-mono space-y-1 text-slate-300">
                  {agentEvents.length > 0 ? (
                    agentEvents.map((ev, i) => (
                      <div
                        key={i}
                        className={
                          ev.kind === 'err'
                            ? 'text-rose-400'
                            : ev.kind === 'repair'
                            ? 'text-amber-300'
                            : ev.kind === 'ok'
                            ? 'text-emerald-300'
                            : 'text-sky-300'
                        }
                      >
                        [{ev.kind}] {ev.text}
                      </div>
                    ))
                  ) : (
                    <div className="text-slate-500">No agent execution logs yet in this session.</div>
                  )}
                </div>
              )}
              {bottomTab === 'history' && (
                <div className="h-48 overflow-y-auto bg-slate-950 p-2.5 text-[11px] space-y-1 text-slate-300">
                  {(activeWs.versions || []).length > 0 ? (
                    activeWs.versions.map((v) => {
                      const b = stageBadge(v.action);
                      return (
                        <button
                          key={v.id}
                          type="button"
                          onClick={() => selectFile(v.file_path)}
                          className="w-full flex items-center justify-between gap-2 rounded px-2 py-1 hover:bg-slate-900 text-left"
                        >
                          <span className="flex items-center gap-2 min-w-0">
                            {b && <span className={`rounded px-1 text-[9px] font-bold ${b.cls}`}>{b.label}</span>}
                            <span className="font-mono text-sky-300 truncate">{v.file_path}</span>
                            <span className="text-slate-500 truncate">{v.summary}</span>
                          </span>
                          <span className="shrink-0 text-[10px] text-slate-500 font-mono">
                            {v.created_at?.slice(11, 19)}
                          </span>
                        </button>
                      );
                    })
                  ) : (
                    <div className="p-2 text-slate-500">No file change versions recorded yet.</div>
                  )}
                </div>
              )}
            </div>
          )}
        </section>

        {/* MIDDLE PANEL — Primary AI Coding Agent Chat */}
        <aside
          className={`${mobilePane === 'chat' ? 'flex' : 'hidden'} ${centerMode === 'chat' ? 'lg:flex' : 'lg:hidden'} order-2 flex-1 min-w-0 flex-col overflow-hidden bg-white dark:bg-slate-950 border-b lg:border-b-0 lg:border-r border-slate-200 dark:border-slate-800`}
        >
          <div className="hidden lg:flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-100/70 dark:bg-slate-900 px-2.5 py-1 text-[10px] font-semibold">
            <div className="flex items-center gap-1">
              <span className="rounded bg-white dark:bg-slate-800 px-2 py-0.5 text-violet-700 dark:text-violet-300">
                AI Agent Chat
              </span>
              <button
                type="button"
                onClick={() => setCenterMode('editor')}
                className="rounded px-2 py-0.5 text-slate-500 hover:bg-slate-200 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-white"
              >
                Code Editor{activeFile ? `: ${activeFile.path.split('/').pop()}` : ''}
              </button>
            </div>
            <button
              type="button"
              onClick={() => {
                setShowBottomPanel((v) => {
                  const next = !v;
                  if (next) {
                    setCenterMode('editor');
                    setMobilePane('editor');
                  }
                  return next;
                });
              }}
              className="inline-flex items-center gap-1 text-slate-500 hover:text-slate-900 dark:hover:text-white"
            >
              <Layers className="h-3 w-3" /> {showBottomPanel ? 'Hide Panel' : 'Stacks & Services'}
            </button>
          </div>
          <div className="border-b border-slate-200 dark:border-slate-800 px-3.5 py-2.5 space-y-2 bg-slate-50/50 dark:bg-slate-900/50">
            <div className="flex items-center justify-between gap-1">
              <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
                <Sparkles className="h-3.5 w-3.5 text-violet-600 dark:text-violet-400" />
                AI Coding Agent
              </div>
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  onClick={handleToggleRuns}
                  className="inline-flex items-center gap-1 rounded border border-slate-200 dark:border-slate-700 px-1.5 py-0.5 text-[10px] text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800"
                  title="Past agent task runs"
                >
                  <History className="h-3 w-3" /> Runs
                </button>
                <button
                  type="button"
                  disabled={editingAi}
                  onClick={handleNewWorkspaceChat}
                  className="inline-flex items-center gap-1 rounded border border-slate-200 dark:border-slate-700 px-1.5 py-0.5 text-[10px] text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50"
                  title="Start a new chat thread"
                >
                  <MessageSquarePlus className="h-3 w-3" /> New
                </button>
              </div>
            </div>
            {showRuns && (
              <div className="max-h-32 overflow-y-auto rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-950 p-1.5 space-y-1 text-[10px]">
                {pastRuns.length ? pastRuns.map((r) => (
                  <div key={r.id} className="flex items-center justify-between gap-1.5 rounded px-1.5 py-1 hover:bg-slate-50 dark:hover:bg-slate-900">
                    <span className="truncate text-slate-700 dark:text-slate-200">
                      <strong className="uppercase text-[9px] text-violet-600 dark:text-violet-400 mr-1">{r.status}</strong>
                      {r.description || r.title}
                    </span>
                    {r.resumable && (
                      <button
                        type="button"
                        onClick={() => { setResumableTaskId(r.id); setShowRuns(false); }}
                        className="shrink-0 rounded bg-amber-600 px-1.5 py-0.5 text-[9px] font-semibold text-white"
                      >
                        Resume
                      </button>
                    )}
                  </div>
                )) : (
                  <div className="p-1 text-slate-400">No previous runs yet.</div>
                )}
              </div>
            )}
            {pendingStaged && (
              <div className="flex items-center justify-between gap-2 rounded-lg border border-amber-300 dark:border-amber-800 bg-amber-50 dark:bg-amber-950/40 px-2.5 py-1.5 text-[10px] text-amber-900 dark:text-amber-200">
                <span><strong>Approval pending:</strong> {pendingStaged.edits?.length || 0} staged change(s)</span>
                <button
                  type="button"
                  onClick={() => setShowReviewPanel(true)}
                  className="font-semibold underline"
                >
                  Review
                </button>
              </div>
            )}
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
                {msg.role === 'user' ? (
                  <div className="whitespace-pre-wrap">{msg.content}</div>
                ) : (
                  <WorkspaceAgentMessage
                    content={msg.content}
                    workspaceFiles={activeWs.files || []}
                    onOpenFile={(fp, ln) => selectFile(fp, ln)}
                  />
                )}
                {msg.analyzed_files?.length > 0 && (
                  <div className="mt-1.5 text-[10px] opacity-75">
                    Analyzed: {msg.analyzed_files.slice(0, 6).join(', ')}
                  </div>
                )}
                {msg.changed_files?.length > 0 && (
                  <InlineChangeCard
                    files={msg.changed_files}
                    diffStats={msg.status === 'staged' || activeWs.staged_changes?.status === 'pending' ? activeWs.diff_stats : null}
                    canUndo={Boolean(activeWs.can_undo)}
                    onViewChanges={() => {
                      setShowChangesPanel(true);
                      setMobilePane('changes');
                      if (msg.changed_files[0]) setSelectedChangePath(msg.changed_files[0]);
                    }}
                    onSelectFile={(fp) => {
                      setShowChangesPanel(true);
                      setMobilePane('changes');
                      setSelectedChangePath(fp);
                    }}
                    onUndo={handleUndoChanges}
                  />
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
                  <div className="space-y-1">
                    <button
                      type="button"
                      onClick={() => setShowTrace((v) => !v)}
                      className="text-[10px] font-semibold underline opacity-80"
                    >
                      {showTrace ? 'Hide' : 'Show'} execution trace ({agentEvents.length})
                    </button>
                    <div className={`space-y-0.5 text-[10px] overflow-y-auto opacity-90 ${showTrace ? 'max-h-40' : 'max-h-16'}`}>
                      {(showTrace ? agentEvents : agentEvents.slice(-3)).map((ev, i) => (
                        <div key={i} className="truncate">{ev.text}</div>
                      ))}
                    </div>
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

        {/* Drag handle: Middle ↔ Changes Review */}
        {showChangesPanel && (
          <div
            onMouseDown={(e) => startPanelResize('right', e)}
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize Changes panel"
            className="hidden lg:block order-3 w-1 cursor-col-resize bg-transparent hover:bg-amber-500/50 transition-colors shrink-0"
          />
        )}

        {/* RIGHT PANEL — Dedicated Changes Review (Claude Code style) */}
        <aside
          style={{ flexBasis: `${rightWidthPct}%` }}
          className={`${mobilePane === 'changes' ? 'flex' : 'hidden'} ${showChangesPanel ? 'lg:flex' : 'lg:hidden'} order-3 w-full lg:w-auto lg:min-w-[260px] lg:max-w-[65%] shrink-0 flex-col overflow-hidden bg-slate-950`}
        >
          <Suspense
            fallback={
              <div className="flex h-full items-center justify-center bg-slate-950 text-xs text-slate-400">
                <Loader2 className="mr-2 h-4 w-4 animate-spin" /> Loading Changes Review…
              </div>
            }
          >
            <ChangesReviewPanel
              workspace={activeWs}
              gitStatus={gitStatus}
              selectedPath={selectedChangePath}
              onSelectPath={(fp) => setSelectedChangePath(fp)}
              approvedDeletes={approvedDeletes}
              onToggleDeleteApproval={(fp, checked) =>
                setApprovedDeletes((prev) => ({ ...prev, [fp]: checked }))
              }
              onApplyFile={(fp, baseHash) => {
                const edit = (activeWs.staged_changes?.edits || []).find((e) => e.path === fp);
                handleApplySingleFile(fp, edit?.action === 'delete', baseHash);
              }}
              onRejectFile={(fp) => handleRejectSingleFile(fp)}
              onApplyAll={handleApplyChanges}
              onRejectAll={handleRejectChanges}
              onUndo={handleUndoChanges}
              busyAction={applying ? 'apply-all' : (applyingFile ? `file:${applyingFile}` : '')}
              hasUnsavedDraftForPath={(fp) =>
                Boolean(openTabs.find((t) => t.path === fp && t.dirty))
              }
            />
          </Suspense>
        </aside>
      </div>
    </div>
  );
}
