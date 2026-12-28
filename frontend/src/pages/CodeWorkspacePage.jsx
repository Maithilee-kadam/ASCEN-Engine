import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Code2,
  Copy,
  Database,
  Download,
  FileCode2,
  FileDiff,
  FileJson,
  FilePlus2,
  FileText,
  Folder,
  FolderOpen,
  FolderPlus,
  FolderUp,
  GitBranch,
  Image as ImageIcon,
  Info,
  Loader2,
  Maximize2,
  Minimize2,
  PanelLeft,
  PanelRight,
  Paperclip,
  Pencil,
  Plus,
  RotateCcw,
  Save,
  Search,
  Send,
  Settings,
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
import InlinePreviewCard from '../components/InlinePreviewCard';
import WorkspaceAgentMessage from '../components/WorkspaceAgentMessage';
import GeneratedFileCard from '../components/GeneratedFileCard';
import WorkspaceChatHistorySidebar from '../components/WorkspaceChatHistorySidebar';
import WorkspaceInsightsPanel from '../components/WorkspaceInsightsPanel';
import {
  buildFileTree,
  classifyToolCategory,
  CodeLinesView,
  DiffLinesView,
  FileTypeIcon,
  formatBytes,
  stageBadge,
  TreeNode,
} from '../components/workspace/fileTreeUtils';

const ChangesReviewPanel = lazy(() => import('../components/ChangesReviewPanel'));

const DEFAULT_LEFT_PCT = 19;
const DEFAULT_CHAT_LEFT_PCT = 20;
const DEFAULT_RIGHT_PCT = 32;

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
  const [showRelated, setShowRelated] = useState(false);
  const [relatedInfo, setRelatedInfo] = useState(null);
  const [applyingFile, setApplyingFile] = useState(null);
  const [showTrace, setShowTrace] = useState(false);
  const [addingFiles, setAddingFiles] = useState(false);
  const [showNewFileInput, setShowNewFileInput] = useState(false);
  const [newFilePath, setNewFilePath] = useState('');
  const [showNewFolderInput, setShowNewFolderInput] = useState(false);
  const [newFolderPath, setNewFolderPath] = useState('');
  const [recentFiles, setRecentFiles] = useState([]);
  const [changesFeedback, setChangesFeedback] = useState(null);
  const [editorFullScreen, setEditorFullScreen] = useState(false);
  const preFullscreenRef = useRef({ showExplorer: true, showChangesPanel: true });

  const [instruction, setInstruction] = useState('');
  const [editingAi, setEditingAi] = useState(false);
  const [applying, setApplying] = useState(false);
  const [approvedDeletes, setApprovedDeletes] = useState({});
  const [showReviewPanel, setShowReviewPanel] = useState(false);
  const [gitStatus, setGitStatus] = useState(null);
  const [selectedChangePath, setSelectedChangePath] = useState(null);
  const [centerMode, setCenterMode] = useState('chat'); // 'chat' | 'editor'
  const [rightTab, setRightTab] = useState('chat'); // 'chat' | 'changes' (used when centerMode === 'editor')
  const [mobilePane, setMobilePane] = useState('chat'); // 'chats' | 'explorer' | 'chat' | 'editor' | 'changes'
  const [workspaceChats, setWorkspaceChats] = useState([]);
  const [loadingChats, setLoadingChats] = useState(false);
  const [chatBusy, setChatBusy] = useState(false);
  const [chatSearchQuery, setChatSearchQuery] = useState('');
  const [showChatHistory, setShowChatHistory] = useState(() => {
    try {
      const v = localStorage.getItem('ascen_cw_show_chat_history');
      return v === null ? true : v === '1';
    } catch {
      return true;
    }
  });
  const [showExplorer, setShowExplorer] = useState(() => {
    try {
      const v = localStorage.getItem('ascen_cw_show_explorer') ?? sessionStorage.getItem('ascen_cw_show_explorer');
      return v === null ? true : v === '1';
    } catch {
      return true;
    }
  });
  const [showChangesPanel, setShowChangesPanel] = useState(() => {
    try {
      const v = localStorage.getItem('ascen_cw_show_changes') ?? sessionStorage.getItem('ascen_cw_show_changes');
      return v === null ? true : v === '1';
    } catch {
      return true;
    }
  });
  const [chatLeftWidthPct, setChatLeftWidthPct] = useState(() => {
    try {
      const n = Number(localStorage.getItem('ascen_cw_chat_left_pct'));
      return Number.isFinite(n) && n >= 14 && n <= 35 ? n : DEFAULT_CHAT_LEFT_PCT;
    } catch {
      return DEFAULT_CHAT_LEFT_PCT;
    }
  });
  const [leftWidthPct, setLeftWidthPct] = useState(() => {
    try {
      const n = Number(localStorage.getItem('ascen_cw_left_pct') ?? sessionStorage.getItem('ascen_cw_left_pct'));
      return Number.isFinite(n) && n >= 14 && n <= 38 ? n : DEFAULT_LEFT_PCT;
    } catch {
      return DEFAULT_LEFT_PCT;
    }
  });
  const [rightWidthPct, setRightWidthPct] = useState(() => {
    try {
      const n = Number(localStorage.getItem('ascen_cw_right_pct') ?? sessionStorage.getItem('ascen_cw_right_pct'));
      return Number.isFinite(n) && n >= 22 && n <= 60 ? n : DEFAULT_RIGHT_PCT;
    } catch {
      return DEFAULT_RIGHT_PCT;
    }
  });
  const layoutRef = useRef(null);
  const [activeAgentTaskId, setActiveAgentTaskId] = useState(null);
  const [resumableTaskId, setResumableTaskId] = useState(null);
  const [agentEvents, setAgentEvents] = useState([]);
  const [agentUsage, setAgentUsage] = useState(null);

  const folderInputRef = useRef(null);
  const zipInputRef = useRef(null);
  const extraFilesInputRef = useRef(null);
  const chatEndRef = useRef(null);
  const lastHandledEventRef = useRef(null);

  useEffect(() => {
    try {
      localStorage.setItem('ascen_cw_show_chat_history', showChatHistory ? '1' : '0');
      localStorage.setItem('ascen_cw_show_explorer', showExplorer ? '1' : '0');
      localStorage.setItem('ascen_cw_show_changes', showChangesPanel ? '1' : '0');
      localStorage.setItem('ascen_cw_chat_left_pct', String(chatLeftWidthPct));
      localStorage.setItem('ascen_cw_left_pct', String(leftWidthPct));
      localStorage.setItem('ascen_cw_right_pct', String(rightWidthPct));
      if (activeWs?.id && !editorFullScreen) {
        localStorage.setItem(
          `ascen_cw_layout_${activeWs.id}`,
          JSON.stringify({
            showChatHistory,
            showExplorer,
            showChangesPanel,
            chatLeftWidthPct,
            leftWidthPct,
            rightWidthPct,
          })
        );
      }
    } catch {
      // ignore storage errors
    }
  }, [activeWs?.id, editorFullScreen, showChatHistory, showExplorer, showChangesPanel, chatLeftWidthPct, leftWidthPct, rightWidthPct]);

  const toggleEditorFullScreen = useCallback(() => {
    setEditorFullScreen((prev) => {
      if (!prev) {
        preFullscreenRef.current = { showExplorer, showChangesPanel };
        setShowExplorer(false);
        setShowChangesPanel(false);
        setCenterMode('editor');
        return true;
      }
      setShowExplorer(preFullscreenRef.current.showExplorer);
      setShowChangesPanel(preFullscreenRef.current.showChangesPanel);
      return false;
    });
  }, [showExplorer, showChangesPanel]);

  const resetLayout = useCallback(() => {
    setEditorFullScreen(false);
    setShowChatHistory(true);
    setShowExplorer(true);
    setShowChangesPanel(true);
    setChatLeftWidthPct(DEFAULT_CHAT_LEFT_PCT);
    setLeftWidthPct(DEFAULT_LEFT_PCT);
    setRightWidthPct(DEFAULT_RIGHT_PCT);
  }, []);

  const startPanelResize = useCallback((side, e) => {
    e.preventDefault();
    const container = layoutRef.current;
    if (!container) return;
    const rect = container.getBoundingClientRect();
    if (!rect.width) return;
    const onMove = (ev) => {
      const relPct = ((ev.clientX - rect.left) / rect.width) * 100;
      if (side === 'left') {
        if (centerMode === 'chat') {
          setChatLeftWidthPct(Math.max(14, Math.min(35, Math.round(relPct))));
        } else {
          setLeftWidthPct(Math.max(14, Math.min(38, Math.round(relPct))));
        }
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
  }, [centerMode]);

  useEffect(() => {
    if (!activeWs?.id) return;
    try {
      localStorage.setItem(`ascen_cw_mode_${activeWs.id}`, centerMode);
      sessionStorage.setItem(`ascen_cw_mode_${activeWs.id}`, centerMode);
    } catch {
      // ignore storage errors
    }
  }, [activeWs?.id, centerMode]);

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
  }, [loadList]);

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
  const activeChatId = activeWs?.active_chat_id || null;

  const loadWorkspaceChats = useCallback(async (wsId, query = '') => {
    if (!wsId) {
      setWorkspaceChats([]);
      return;
    }
    setLoadingChats(true);
    try {
      const list = await api.listWorkspaceChats(wsId, query);
      setWorkspaceChats(Array.isArray(list) ? list : []);
    } catch {
      // ignore chat list errors
    } finally {
      setLoadingChats(false);
    }
  }, []);

  useEffect(() => {
    if (!activeWsId) {
      setWorkspaceChats([]);
      return;
    }
    const timer = setTimeout(() => {
      loadWorkspaceChats(activeWsId, chatSearchQuery);
    }, chatSearchQuery ? 150 : 0);
    return () => clearTimeout(timer);
  }, [activeWsId, chatSearchQuery, loadWorkspaceChats]);

  useEffect(() => {
    if (!liveTaskEvent || !activeWsId) return;
    if (lastHandledEventRef.current === liveTaskEvent) return;
    const { event, data } = liveTaskEvent;
    if (!data || data.workspace_id !== activeWsId) return;
    lastHandledEventRef.current = liveTaskEvent;

    const eventForDifferentChat = Boolean(
      data.chat_id && activeChatId && data.chat_id !== activeChatId
    );
    if (eventForDifferentChat) {
      if (['agent_staged', 'agent_completed', 'agent_cancelled', 'agent_error'].includes(event)) {
        setEditingAi(false);
        setActiveAgentTaskId(null);
        loadWorkspaceChats(activeWsId, chatSearchQuery);
      }
      return;
    }

    if (event === 'agent_plan') {
      if (data.task_id) setActiveAgentTaskId(data.task_id);
    } else if (event === 'agent_subtask_started' || event === 'agent_subtask_completed') {
      // Subtask events handled silently; backend task lifecycle preserved.
    } else if (event === 'agent_tool_call') {
      const cat = classifyToolCategory(data.tool);
      setAgentEvents((prev) => [
        ...prev.slice(-29),
        {
          category: cat,
          status: 'active',
          path: data.path || '',
          detail: `Calling ${data.tool}${data.path ? ` (${data.path})` : ''}…`,
          text: `${cat}: Calling ${data.tool}${data.path ? ` (${data.path})` : ''}…`,
        },
      ]);
    } else if (event === 'agent_tool_result') {
      const cat = data.ok ? classifyToolCategory(data.tool) : 'Error';
      const dur = typeof data.duration_ms === 'number' ? `${data.duration_ms}ms` : '';
      setAgentEvents((prev) => [
        ...prev.slice(-29),
        {
          category: cat,
          status: data.ok ? 'ok' : 'err',
          path: data.path || '',
          duration: dur,
          detail: data.summary || `${data.tool} done`,
          text: data.summary || `${data.tool} done`,
        },
      ]);
    } else if (event === 'agent_repair') {
      setAgentEvents((prev) => [
        ...prev.slice(-29),
        {
          category: 'Recovery',
          status: 'repair',
          path: '',
          detail: `Auto-repair attempt ${data.attempt}/${data.max_attempts}`,
          text: `Auto-repair attempt ${data.attempt}/${data.max_attempts}`,
        },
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
      api.getWorkspaceSummary(activeWsId).then(setWsSummary).catch(() => {});
      loadWorkspaceChats(activeWsId, chatSearchQuery);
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
        setNotice('Agent completed.');
      }
    } else if (event === 'agent_cancelled') {
      setEditingAi(false);
      setActiveAgentTaskId(null);
      setResumableTaskId(data.task_id || null);
      setNotice('Agent stopped. Any already-staged changes were preserved.');
      api.getWorkspace(activeWsId).then(setActiveWs).catch(() => {});
      loadWorkspaceChats(activeWsId, chatSearchQuery);
    } else if (event === 'agent_error') {
      setEditingAi(false);
      setActiveAgentTaskId(null);
      setResumableTaskId(data.resumable === false ? null : (data.task_id || null));
      setAgentEvents((prev) => [
        ...prev.slice(-29),
        {
          category: 'Error',
          status: 'err',
          path: '',
          detail: data.message || 'Agent run failed.',
          text: data.message || 'Agent run failed.',
        },
      ]);
      setError(data.message || 'Agent run failed.');
      api.getWorkspace(activeWsId).then(setActiveWs).catch(() => {});
      loadWorkspaceChats(activeWsId, chatSearchQuery);
    }
  }, [liveTaskEvent, activeWsId, activeChatId, chatSearchQuery, loadWorkspaceChats]);

  // Safety poll fallback so UI never hangs on "Agent working..." if a WebSocket event is missed
  useEffect(() => {
    if (!editingAi || !activeAgentTaskId || !activeWsId) return undefined;
    let cancelled = false;
    const timer = setInterval(async () => {
      try {
        const task = await api.getTask(activeAgentTaskId);
        if (cancelled || !task) return;
        if (['completed', 'failed', 'cancelled'].includes(task.status)) {
          setEditingAi(false);
          setActiveAgentTaskId(null);
          if (task.status === 'failed') {
            setError(task.error_message || 'Agent run failed.');
            setResumableTaskId(task.checkpoint_json && Object.keys(task.checkpoint_json).length > 0 ? activeAgentTaskId : null);
          } else if (task.status === 'cancelled') {
            setResumableTaskId(activeAgentTaskId);
          }
          api.getWorkspace(activeWsId).then(setActiveWs).catch(() => {});
          loadWorkspaceChats(activeWsId, chatSearchQuery);
        }
      } catch {
        // ignore transient poll error
      }
    }, 3000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [editingAi, activeAgentTaskId, activeWsId, chatSearchQuery, loadWorkspaceChats]);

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
      setAgentEvents([]);
      setActiveAgentTaskId(null);
      setResumableTaskId(null);
      setShowReviewPanel(Boolean(detail.staged_changes?.status === 'pending'));
      setExplorerTab('files');
      setGlobalResults(null);
      setGitStatus(null);
      setSelectedChangePath(null);
      setChangesFeedback(null);
      setEditorFullScreen(false);
      let savedMode = 'chat';
      try {
        const stored = localStorage.getItem(`ascen_cw_mode_${wsId}`) ?? sessionStorage.getItem(`ascen_cw_mode_${wsId}`);
        if (stored === 'editor' || stored === 'chat') savedMode = stored;
        const savedLayout = JSON.parse(
          localStorage.getItem(`ascen_cw_layout_${wsId}`) ?? sessionStorage.getItem(`ascen_cw_layout_${wsId}`) ?? 'null'
        );
        if (savedLayout && typeof savedLayout === 'object') {
          if (typeof savedLayout.showChatHistory === 'boolean') setShowChatHistory(savedLayout.showChatHistory);
          if (typeof savedLayout.showExplorer === 'boolean') setShowExplorer(savedLayout.showExplorer);
          if (typeof savedLayout.showChangesPanel === 'boolean') setShowChangesPanel(savedLayout.showChangesPanel);
          if (Number.isFinite(savedLayout.chatLeftWidthPct) && savedLayout.chatLeftWidthPct >= 14 && savedLayout.chatLeftWidthPct <= 35) {
            setChatLeftWidthPct(savedLayout.chatLeftWidthPct);
          }
          if (Number.isFinite(savedLayout.leftWidthPct) && savedLayout.leftWidthPct >= 14 && savedLayout.leftWidthPct <= 38) {
            setLeftWidthPct(savedLayout.leftWidthPct);
          }
          if (Number.isFinite(savedLayout.rightWidthPct) && savedLayout.rightWidthPct >= 22 && savedLayout.rightWidthPct <= 60) {
            setRightWidthPct(savedLayout.rightWidthPct);
          }
        }
        const savedRecent = JSON.parse(sessionStorage.getItem(`ascen_cw_recent_${wsId}`) || '[]');
        setRecentFiles(Array.isArray(savedRecent) ? savedRecent.slice(0, 5) : []);
      } catch {
        setRecentFiles([]);
      }
      setChatSearchQuery('');
      setCenterMode(savedMode);
      setRightTab('chat');
      loadWorkspaceChats(wsId, '');
      refreshUsage(wsId);
      api.getWorkspaceSummary(wsId).then(setWsSummary).catch(() => setWsSummary(null));
      api.getWorkspaceGitStatus(wsId).then(setGitStatus).catch(() => setGitStatus(null));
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
        setRecentFiles((prev) => {
          const next = [fData.path, ...prev.filter((p) => p !== fData.path)].slice(0, 5);
          try {
            sessionStorage.setItem(`ascen_cw_recent_${activeWs.id}`, JSON.stringify(next));
          } catch {
            // ignore storage errors
          }
          return next;
        });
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

  const handleCreateNewFolder = async (e) => {
    e?.preventDefault();
    const raw = newFolderPath.trim().replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
    if (!activeWs || !raw) return;
    if (raw.split('/').some((seg) => seg === '..' || !seg)) {
      setError('Invalid folder path.');
      return;
    }
    setError('');
    try {
      const placeholder = `${raw}/.gitkeep`;
      await api.saveWorkspaceFile(activeWs.id, {
        path: placeholder,
        content: '',
        summary: `Created folder ${raw}`,
      });
      const detail = await api.getWorkspace(activeWs.id);
      setActiveWs(detail);
      setExpandedDirs((prev) => ({ ...prev, [raw]: true }));
      setNewFolderPath('');
      setShowNewFolderInput(false);
      setNotice(`Created folder ${raw}/.`);
    } catch (err) {
      setError(err?.message || 'Could not create folder.');
    }
  };

  const handleDuplicateFile = async (filePath) => {
    if (!activeWs) return;
    setError('');
    try {
      const src = await api.getWorkspaceFile(activeWs.id, filePath);
      const lastSlash = filePath.lastIndexOf('/');
      const dir = lastSlash >= 0 ? filePath.slice(0, lastSlash + 1) : '';
      const name = lastSlash >= 0 ? filePath.slice(lastSlash + 1) : filePath;
      const dot = name.lastIndexOf('.');
      const copyName = dot > 0 ? `${name.slice(0, dot)}.copy${name.slice(dot)}` : `${name}.copy`;
      const targetPath = `${dir}${copyName}`;
      const created = await api.saveWorkspaceFile(activeWs.id, {
        path: targetPath,
        content: src.content || '',
        summary: `Duplicated ${filePath} to ${targetPath}`,
      });
      const detail = await api.getWorkspace(activeWs.id);
      setActiveWs(detail);
      setActiveFile(created);
      setOpenTabs((prev) =>
        prev.some((t) => t.path === created.path) ? prev : [...prev, { path: created.path, dirty: false }]
      );
      setDraftContent(created.content || '');
      setEditorTab('code');
      setNotice(`Duplicated ${filePath} → ${targetPath}.`);
    } catch (err) {
      setError(err?.message || 'Could not duplicate file.');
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
    if (!activeWs || editingAi || chatBusy) return;
    setError('');
    setChatBusy(true);
    try {
      const detail = await api.createWorkspaceChat(activeWs.id);
      setActiveWs(detail);
      setAgentEvents([]);
      setResumableTaskId(null);
      setApprovedDeletes({});
      setSelectedChangePath(null);
      setChangesFeedback(null);
      setShowReviewPanel(false);
      await loadWorkspaceChats(activeWs.id, chatSearchQuery);
      setNotice('Started a new AI Agent conversation.');
    } catch (err) {
      setError(err?.message || 'Could not start a new chat thread.');
    } finally {
      setChatBusy(false);
    }
  };

  const handleSelectWorkspaceChat = async (chatId) => {
    if (!activeWs || !chatId || chatBusy) return;
    if (chatId === activeWs.active_chat_id) return;
    setError('');
    setChatBusy(true);
    try {
      const detail = await api.activateWorkspaceChat(activeWs.id, chatId);
      setActiveWs(detail);
      setAgentEvents([]);
      setResumableTaskId(null);
      setApprovedDeletes({});
      setSelectedChangePath(detail.staged_changes?.edits?.[0]?.path || null);
      setChangesFeedback(null);
      setShowReviewPanel(Boolean(detail.staged_changes?.status === 'pending'));
      setMobilePane('chat');
      await loadWorkspaceChats(activeWs.id, chatSearchQuery);
    } catch (err) {
      setError(err?.message || 'Could not open conversation.');
    } finally {
      setChatBusy(false);
    }
  };

  const handleRenameWorkspaceChat = async (chatId, newTitle) => {
    if (!activeWs || !chatId || !newTitle?.trim()) return;
    setError('');
    try {
      await api.renameWorkspaceChat(activeWs.id, chatId, newTitle.trim());
      await loadWorkspaceChats(activeWs.id, chatSearchQuery);
    } catch (err) {
      setError(err?.message || 'Could not rename conversation.');
    }
  };

  const handleDeleteWorkspaceChat = async (chatId) => {
    if (!activeWs || !chatId || chatBusy) return;
    setError('');
    setChatBusy(true);
    try {
      const detail = await api.deleteWorkspaceChat(activeWs.id, chatId);
      setActiveWs(detail);
      setAgentEvents([]);
      setApprovedDeletes({});
      setSelectedChangePath(detail.staged_changes?.edits?.[0]?.path || null);
      setChangesFeedback(null);
      setShowReviewPanel(Boolean(detail.staged_changes?.status === 'pending'));
      await loadWorkspaceChats(activeWs.id, chatSearchQuery);
      setNotice('Conversation deleted.');
    } catch (err) {
      setError(err?.message || 'Could not delete conversation.');
    } finally {
      setChatBusy(false);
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
      setChangesFeedback({ type: 'ok', text: res.message });
    } catch (err) {
      const msg = err?.message || 'Could not apply file change.';
      setError(msg);
      setChangesFeedback({ type: 'err', text: msg });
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
      setChangesFeedback({ type: 'ok', text: res.message });
    } catch (err) {
      const msg = err?.message || 'Could not reject file change.';
      setError(msg);
      setChangesFeedback({ type: 'err', text: msg });
    } finally {
      setApplyingFile(null);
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
    setAgentEvents([]);
    setResumableTaskId(null);
    try {
      const started = await api.runWorkspaceAgent(activeWs.id, {
        instruction: text,
        active_file: activeFile?.path || null,
        chat_id: activeWs.active_chat_id || null,
      });
      setActiveAgentTaskId(started.task_id);
      setApprovedDeletes({});
      refreshUsage(activeWs.id, started.task_id);
      loadWorkspaceChats(activeWs.id, chatSearchQuery);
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
      setChangesFeedback({ type: 'ok', text: res.message });
    } catch (err) {
      const msg = err?.message || 'Could not apply changes.';
      setError(msg);
      setChangesFeedback({ type: 'err', text: msg });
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
      setChangesFeedback({ type: 'ok', text: res.message });
    } catch (err) {
      const msg = err?.message || 'Could not reject changes.';
      setError(msg);
      setChangesFeedback({ type: 'err', text: msg });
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
      setChangesFeedback({ type: 'ok', text: res.message });
    } catch (err) {
      const msg = err?.message || 'Nothing to undo.';
      setError(msg);
      setChangesFeedback({ type: 'err', text: msg });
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
            onClick={() =>
              centerMode === 'chat'
                ? setShowChatHistory((v) => !v)
                : setShowExplorer((v) => !v)
            }
            title={centerMode === 'chat' ? 'Toggle Chat History' : 'Toggle Project Explorer'}
            className={`hidden lg:inline-flex items-center gap-1 rounded-lg border px-2 py-1.5 text-xs font-medium ${
              (centerMode === 'chat' ? showChatHistory : showExplorer)
                ? 'border-sky-400 bg-sky-50 text-sky-700 dark:border-sky-700 dark:bg-sky-950/40 dark:text-sky-300'
                : 'border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            <PanelLeft className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => setShowChangesPanel((v) => !v)}
            title="Toggle Right Panel (AI Agent Chat / Changes Review)"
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
            onClick={resetLayout}
            title="Reset panel layout (20% / 48% / 32%)"
            aria-label="Reset panel layout"
            className="hidden lg:inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 px-2 py-1.5 text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800"
          >
            <RotateCcw className="h-3.5 w-3.5" />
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

      {/* Top central mode switcher (desktop) — keeps Left Explorer unchanged */}
      <div className="hidden lg:flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-50/90 dark:bg-slate-900/90 px-3 py-1.5 text-xs shrink-0">
        <div
          role="tablist"
          aria-label="Workspace mode"
          className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 p-0.5"
        >
          <button
            type="button"
            role="tab"
            aria-selected={centerMode === 'chat'}
            onClick={() => setCenterMode('chat')}
            className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-[11px] font-semibold transition-colors ${
              centerMode === 'chat'
                ? 'bg-violet-600 text-white shadow-sm'
                : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            <Sparkles className="h-3.5 w-3.5" />
            AI Agent Chat
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={centerMode === 'editor'}
            onClick={() => {
              setCenterMode('editor');
              setShowChangesPanel(true);
            }}
            className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-[11px] font-semibold transition-colors ${
              centerMode === 'editor'
                ? 'bg-violet-600 text-white shadow-sm'
                : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            <Code2 className="h-3.5 w-3.5" />
            Code Editor
          </button>
        </div>
        <div className="flex items-center gap-2 text-[10px] text-slate-500 dark:text-slate-400">
          {centerMode === 'chat' ? (
            <span>Chat History · AI Agent Chat · Changes Review</span>
          ) : (
            <span>Explorer · Monaco Editor · {rightTab === 'chat' ? 'AI Agent Chat' : 'Changes Review'}</span>
          )}
        </div>
      </div>

      {/* Responsive mobile panel switcher */}
      <div className="flex lg:hidden items-center gap-1 border-b border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-900 px-2 py-1 text-[11px] font-semibold">
        {[
          centerMode === 'chat' ? ['chats', 'Chats'] : ['explorer', 'Explorer'],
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

      {/* Three-panel layout: Chat History (20%) | AI Chat (48%) | Changes Review (32%) in Chat mode; Explorer | Editor | Chat/Changes in Editor mode */}
      <div ref={layoutRef} className="flex flex-1 flex-col lg:flex-row overflow-hidden min-h-0">
        {/* LEFT PANEL — Chat History in AI Agent Chat mode; Project Explorer in Code Editor mode */}
        <aside
          style={{ flexBasis: `${centerMode === 'chat' ? chatLeftWidthPct : leftWidthPct}%` }}
          className={`${
            centerMode === 'chat'
              ? (mobilePane === 'chats' ? 'flex' : 'hidden')
              : (mobilePane === 'explorer' ? 'flex' : 'hidden')
          } ${
            (centerMode === 'chat' ? showChatHistory : showExplorer) ? 'lg:flex' : 'lg:hidden'
          } order-1 w-full lg:w-auto lg:min-w-[200px] lg:max-w-[420px] shrink-0 border-b lg:border-b-0 lg:border-r border-slate-200 dark:border-slate-800 flex-col overflow-hidden bg-slate-50/40 dark:bg-slate-950`}
        >
          {centerMode === 'chat' ? (
            <WorkspaceChatHistorySidebar
              chats={workspaceChats}
              activeChatId={activeWs.active_chat_id || null}
              loading={loadingChats}
              busy={editingAi || chatBusy}
              searchQuery={chatSearchQuery}
              onSearchChange={setChatSearchQuery}
              onNewChat={handleNewWorkspaceChat}
              onSelectChat={handleSelectWorkspaceChat}
              onRenameChat={handleRenameWorkspaceChat}
              onDeleteChat={handleDeleteWorkspaceChat}
            />
          ) : (
            <>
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
                onClick={() => { setExplorerTab('files'); setShowNewFolderInput(false); setShowNewFileInput((v) => !v); }}
                title="Create new file"
                aria-label="Create new file"
                className="inline-flex items-center rounded px-1 py-1 text-slate-500 hover:bg-slate-200 dark:hover:bg-slate-800 hover:text-slate-800 dark:hover:text-white"
              >
                <Plus className="h-3 w-3" />
              </button>
              <button
                type="button"
                onClick={() => { setExplorerTab('files'); setShowNewFileInput(false); setShowNewFolderInput((v) => !v); }}
                title="Create new folder"
                aria-label="Create new folder"
                className="inline-flex items-center rounded px-1 py-1 text-slate-500 hover:bg-slate-200 dark:hover:bg-slate-800 hover:text-slate-800 dark:hover:text-white"
              >
                <FolderPlus className="h-3 w-3" />
              </button>
              <button
                type="button"
                disabled={addingFiles}
                onClick={() => extraFilesInputRef.current?.click()}
                title="Add more files to this workspace"
                aria-label="Add more files"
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
              {showNewFolderInput && (
                <form onSubmit={handleCreateNewFolder} className="flex gap-1 p-2 border-b border-slate-200 dark:border-slate-800 bg-sky-50/40 dark:bg-slate-900">
                  <input
                    type="text"
                    value={newFolderPath}
                    onChange={(e) => setNewFolderPath(e.target.value)}
                    placeholder="src/new-folder"
                    autoFocus
                    className="flex-1 min-w-0 rounded border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 px-2 py-0.5 text-[11px] font-mono focus:outline-none focus:border-violet-500"
                  />
                  <button type="submit" disabled={!newFolderPath.trim()} className="rounded bg-sky-600 px-2 py-0.5 text-[10px] font-semibold text-white disabled:opacity-50">
                    Mkdir
                  </button>
                </form>
              )}
              {recentFiles.length > 0 && !fileQuery.trim() && (
                <div className="border-b border-slate-200/80 dark:border-slate-800/80 px-2 py-1.5 space-y-0.5">
                  <div className="flex items-center gap-1 text-[9px] font-semibold uppercase tracking-wide text-slate-400">
                    <Clock className="h-2.5 w-2.5" /> Recent
                  </div>
                  <div className="flex flex-wrap gap-1">
                    {recentFiles.map((rp) => (
                      <button
                        key={rp}
                        type="button"
                        onClick={() => selectFile(rp)}
                        title={rp}
                        className={`rounded border px-1.5 py-0.5 text-[10px] font-mono truncate max-w-[120px] ${
                          activeFile?.path === rp
                            ? 'border-violet-400 bg-violet-50 text-violet-700 dark:border-violet-700 dark:bg-violet-950/40 dark:text-violet-200'
                            : 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300 hover:border-slate-300'
                        }`}
                      >
                        {rp.split('/').pop()}
                      </button>
                    ))}
                  </div>
                </div>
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
                  onDuplicateFile={handleDuplicateFile}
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
              <WorkspaceInsightsPanel
                workspaceId={activeWs.id}
                activeFilePath={activeFile?.path || null}
                relatedInfo={relatedInfo}
                summary={wsSummary}
                onOpenFile={(fp) => selectFile(fp)}
              />
            </div>
          )}
          {/* Read-only Git & AI Draft Changes indicator inside Explorer */}
          <div className="border-t border-slate-200 dark:border-slate-800 px-3 py-2 text-[10px] space-y-1 bg-slate-50/70 dark:bg-slate-900/50">
            <button
              type="button"
              onClick={() => { setShowChangesPanel(true); setRightTab('changes'); setMobilePane('changes'); }}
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
            </>
          )}
        </aside>

        {/* Drag handle: Left ↔ Middle */}
        {(centerMode === 'chat' ? showChatHistory : showExplorer) && (
          <div
            onMouseDown={(e) => startPanelResize('left', e)}
            role="separator"
            aria-orientation="vertical"
            aria-label={centerMode === 'chat' ? 'Resize Chat History panel' : 'Resize Explorer panel'}
            className="hidden lg:block order-1 w-1 cursor-col-resize bg-transparent hover:bg-violet-500/50 transition-colors shrink-0"
          />
        )}

        {/* MIDDLE (EDITOR MODE) — Full Monaco Code Editor & Bottom Drawer (kept mounted to preserve unsaved drafts) */}
        <section
          key="workspace-code-editor"
          className={`${mobilePane === 'editor' ? 'flex' : 'hidden'} ${centerMode === 'editor' ? 'lg:flex' : 'lg:hidden'} order-2 flex-1 flex-col min-w-0 min-h-[260px] overflow-hidden border-b lg:border-b-0 lg:border-r border-slate-200 dark:border-slate-800`}
        >
          <div className="hidden lg:flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-100/70 dark:bg-slate-900 px-2.5 py-1 text-[10px] font-semibold">
            <div className="flex items-center gap-1">
              <span className="rounded bg-white dark:bg-slate-800 px-2 py-0.5 text-slate-800 dark:text-slate-100">
                Code Editor{activeFile ? `: ${activeFile.path.split('/').pop()}` : ''}
              </span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={toggleEditorFullScreen}
                title={editorFullScreen ? 'Exit full-screen editor' : 'Full-screen editor'}
                aria-label={editorFullScreen ? 'Exit full-screen editor' : 'Full-screen editor'}
                className="inline-flex items-center gap-1 rounded border border-slate-200 dark:border-slate-700 px-1.5 py-0.5 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-800"
              >
                {editorFullScreen ? <Minimize2 className="h-3 w-3" /> : <Maximize2 className="h-3 w-3" />}
                {editorFullScreen ? 'Exit' : 'Focus'}
              </button>
              <button
                type="button"
                onClick={() => {
                  setEditorFullScreen(false);
                  setShowChangesPanel(true);
                  setRightTab('changes');
                  if (activeFile) setSelectedChangePath(activeFile.path);
                }}
                className="text-amber-600 dark:text-amber-400 hover:underline"
              >
                Changes Review ({activeWs.diff_stats?.total_files || 0})
              </button>
            </div>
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
                        onClick={() => handleApplySingleFile(ed.path, ed.action === 'delete', ed.base_hash || null)}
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
                <div className="flex items-center gap-1.5 min-w-0">
                  <nav aria-label="File breadcrumb" className="flex items-center gap-0.5 font-mono text-xs min-w-0 truncate">
                    {activeFile.path.split('/').map((seg, i, arr) => (
                      <span key={`${seg}-${i}`} className="inline-flex items-center gap-0.5 min-w-0">
                        {i > 0 && <ChevronRight className="h-3 w-3 shrink-0 text-slate-400" />}
                        <span
                          className={
                            i === arr.length - 1
                              ? 'font-semibold text-slate-900 dark:text-slate-100 truncate'
                              : 'text-slate-500 dark:text-slate-400 truncate'
                          }
                        >
                          {seg}
                        </span>
                      </span>
                    ))}
                  </nav>
                  <span className="rounded bg-slate-200/70 dark:bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-600 dark:text-slate-300 shrink-0">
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
                        onClick={() => {
                          const ed = (activeWs.staged_changes?.edits || []).find((e) => e.path === activeFile.path);
                          handleApplySingleFile(activeFile.path, activeFile.staged_action === 'delete', ed?.base_hash || null);
                        }}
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
        </section>

        {/* SINGLE-INSTANCE AI AGENT CHAT PANEL — Middle in Chat mode, Right in Code Editor mode */}
        <aside
          key="workspace-ai-chat"
          style={centerMode === 'editor' ? { flexBasis: `${rightWidthPct}%` } : undefined}
          className={`${mobilePane === 'chat' ? 'flex' : 'hidden'} ${
            centerMode === 'chat'
              ? 'lg:flex order-2 flex-1 min-w-0 lg:min-w-[300px] border-r border-slate-200 dark:border-slate-800'
              : showChangesPanel && rightTab === 'chat'
                ? 'lg:flex order-3 w-full lg:w-auto lg:min-w-[260px] lg:max-w-[65%] shrink-0'
                : 'lg:hidden order-3'
          } flex-col overflow-hidden bg-white dark:bg-slate-950 border-b lg:border-b-0`}
        >
          {centerMode === 'editor' ? (
            <div className="hidden lg:flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-100/80 dark:bg-slate-900 px-2.5 py-1 text-[10px] font-semibold shrink-0">
              <div className="flex items-center gap-1" role="tablist" aria-label="Right panel tabs">
                <button
                  type="button"
                  role="tab"
                  aria-selected={rightTab === 'chat'}
                  onClick={() => setRightTab('chat')}
                  className="inline-flex items-center gap-1 rounded bg-white dark:bg-slate-800 px-2 py-0.5 text-violet-700 dark:text-violet-300 shadow-xs"
                >
                  <Sparkles className="h-3 w-3" /> AI Agent Chat
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={rightTab === 'changes'}
                  onClick={() => setRightTab('changes')}
                  className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-slate-500 hover:bg-slate-200 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-white"
                >
                  <FileDiff className="h-3 w-3" /> Changes Review
                  {(activeWs.diff_stats?.total_files || 0) > 0 && (
                    <span className="rounded bg-amber-500/20 px-1 font-mono text-[9px] text-amber-600 dark:text-amber-300">
                      {activeWs.diff_stats.total_files}
                    </span>
                  )}
                </button>
              </div>
            </div>
          ) : (
            <div className="hidden lg:flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-100/70 dark:bg-slate-900 px-2.5 py-1 text-[10px] font-semibold shrink-0">
              <span className="inline-flex items-center gap-1 text-violet-700 dark:text-violet-300">
                <Sparkles className="h-3 w-3" /> AI Agent Chat
              </span>
            </div>
          )}
          {(pendingStaged || agentUsage) && (
            <div className="border-b border-slate-200 dark:border-slate-800 px-3.5 py-2 space-y-2 bg-slate-50/50 dark:bg-slate-900/50">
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
            </div>
          )}

          <div className="flex-1 overflow-y-auto p-3 space-y-3">
            {(activeWs.conversation_history || []).map((msg, idx) => (
              <div
                key={idx}
                role={msg.status === 'error' ? 'alert' : undefined}
                className={`rounded-2xl px-3.5 py-2.5 text-xs leading-relaxed ${
                  msg.role === 'user'
                    ? 'ml-6 ascen-gradient text-white'
                    : msg.status === 'error'
                    ? 'mr-2 border border-rose-300 dark:border-rose-800/70 bg-rose-50 dark:bg-rose-950/40 text-rose-800 dark:text-rose-200'
                    : 'mr-2 border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-900 text-slate-800 dark:text-slate-100'
                }`}
              >
                {msg.role === 'user' ? (
                  <>
                    <div className="whitespace-pre-wrap">{msg.content}</div>
                    {Array.isArray(msg.attached_paths) && msg.attached_paths.length > 0 && (
                      <div className="mt-1.5 flex flex-wrap gap-1">
                        {msg.attached_paths.map((ap) => (
                          <span
                            key={ap}
                            className="inline-flex items-center gap-1 rounded bg-white/20 px-1.5 py-0.5 text-[10px] font-mono"
                          >
                            <Paperclip className="h-2.5 w-2.5" />
                            {ap}
                          </span>
                        ))}
                      </div>
                    )}
                  </>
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
                      setRightTab('changes');
                      setMobilePane('changes');
                      if (msg.changed_files[0]) setSelectedChangePath(msg.changed_files[0]);
                    }}
                    onSelectFile={(fp) => {
                      setShowChangesPanel(true);
                      setRightTab('changes');
                      setMobilePane('changes');
                      setSelectedChangePath(fp);
                    }}
                    onUndo={handleUndoChanges}
                  />
                )}
                {Array.isArray(msg.artifacts) && msg.artifacts.length > 0 && (
                  <div className="mt-2 space-y-2">
                    {msg.artifacts.map((art, ai) =>
                      art?.type === 'generated_file' ? (
                        <GeneratedFileCard key={art.file_id || `ws-art-${ai}`} artifact={art} />
                      ) : null
                    )}
                  </div>
                )}
                {Array.isArray(msg.previews) && msg.previews.length > 0 && (
                  <div className="space-y-1.5">
                    {msg.previews.map((pv) => (
                      <InlinePreviewCard
                        key={pv.service_id}
                        workspaceId={activeWs.id}
                        preview={pv}
                      />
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
                  <div className="space-y-1">
                    <button
                      type="button"
                      onClick={() => setShowTrace((v) => !v)}
                      className="text-[10px] font-semibold underline opacity-80"
                    >
                      {showTrace ? 'Hide' : 'Show'} execution trace ({agentEvents.length})
                    </button>
                    <div className={`space-y-1 text-[10px] overflow-y-auto opacity-95 ${showTrace ? 'max-h-48' : 'max-h-20'}`}>
                      {(showTrace ? agentEvents : agentEvents.slice(-3)).map((ev, i) => (
                        <div key={i} className="flex items-start justify-between gap-1.5 rounded bg-white/60 dark:bg-slate-900/60 px-1.5 py-0.5">
                          <div className="min-w-0 truncate">
                            {ev.category && (
                              <span
                                className={`mr-1 rounded px-1 py-0.2 text-[8px] font-bold uppercase ${
                                  ev.status === 'err'
                                    ? 'bg-rose-200 text-rose-800 dark:bg-rose-950 dark:text-rose-300'
                                    : ev.status === 'repair'
                                    ? 'bg-amber-200 text-amber-800 dark:bg-amber-950 dark:text-amber-300'
                                    : 'bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300'
                                }`}
                              >
                                {ev.category}
                              </span>
                            )}
                            <span>{ev.detail || ev.text}</span>
                          </div>
                          {ev.duration && (
                            <span className="shrink-0 font-mono text-[9px] text-slate-500">
                              {ev.duration}
                            </span>
                          )}
                        </div>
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
            className="border-t border-slate-200 dark:border-slate-800 p-3 bg-white dark:bg-slate-950"
          >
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

        {/* RIGHT PANEL — Dedicated Changes Review (always right in Chat mode; tabbed with AI Chat in Editor mode) */}
        <aside
          key="workspace-changes-review"
          style={{ flexBasis: `${rightWidthPct}%` }}
          className={`${mobilePane === 'changes' ? 'flex' : 'hidden'} ${
            showChangesPanel && (centerMode === 'chat' || rightTab === 'changes')
              ? 'lg:flex'
              : 'lg:hidden'
          } order-3 w-full lg:w-auto lg:min-w-[260px] lg:max-w-[65%] shrink-0 flex-col overflow-hidden bg-slate-950`}
        >
          {centerMode === 'editor' && (
            <div className="hidden lg:flex items-center justify-between border-b border-slate-800 bg-slate-900 px-2.5 py-1 text-[10px] font-semibold shrink-0">
              <div className="flex items-center gap-1" role="tablist" aria-label="Right panel tabs">
                <button
                  type="button"
                  role="tab"
                  aria-selected={rightTab === 'chat'}
                  onClick={() => setRightTab('chat')}
                  className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-slate-400 hover:bg-slate-800 hover:text-white"
                >
                  <Sparkles className="h-3 w-3" /> AI Agent Chat
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={rightTab === 'changes'}
                  onClick={() => setRightTab('changes')}
                  className="inline-flex items-center gap-1 rounded bg-slate-800 px-2 py-0.5 text-amber-300"
                >
                  <FileDiff className="h-3 w-3" /> Changes Review
                  {(activeWs.diff_stats?.total_files || 0) > 0 && (
                    <span className="rounded bg-amber-500/20 px-1 font-mono text-[9px] text-amber-300">
                      {activeWs.diff_stats.total_files}
                    </span>
                  )}
                </button>
              </div>
            </div>
          )}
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
              feedback={changesFeedback}
            />
          </Suspense>
        </aside>
      </div>
    </div>
  );
}
