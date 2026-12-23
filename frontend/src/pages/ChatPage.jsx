import { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertCircle,
  Check,
  CheckCircle2,
  Download,
  FileDiff,
  Folder,
  Loader2,
  MessageSquare,
  Plus,
  Trash2,
  Undo2,
  X,
} from 'lucide-react';
import AIStatusPanel, { EMPTY_MODEL_STATUS } from '../components/AIStatusPanel';
import MessageBubble from '../components/MessageBubble';
import PromptComposer from '../components/PromptComposer';
import { api } from '../services/api';

const EMPTY_WS_UPLOAD = {
  status: 'idle', // idle | uploading | ready | error
  name: '',
  fileCount: 0,
  error: '',
};

const DETACHED_WS_KEY = 'ascen_detached_conv_ws';

function getDetachedWorkspaceId(convId) {
  if (!convId) return null;
  try {
    const raw = localStorage.getItem(DETACHED_WS_KEY);
    if (!raw) return null;
    const map = JSON.parse(raw);
    return map && typeof map === 'object' ? map[convId] || null : null;
  } catch {
    return null;
  }
}

function setDetachedWorkspaceId(convId, wsId) {
  if (!convId) return;
  try {
    const raw = localStorage.getItem(DETACHED_WS_KEY);
    const map = raw ? JSON.parse(raw) : {};
    const next = map && typeof map === 'object' ? { ...map } : {};
    if (wsId) {
      next[convId] = wsId;
    } else {
      delete next[convId];
    }
    localStorage.setItem(DETACHED_WS_KEY, JSON.stringify(next));
  } catch {
    // ignore storage errors
  }
}

function editBadge(action) {
  if (action === 'create') {
    return {
      label: 'A',
      cls: 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300',
    };
  }
  if (action === 'delete') {
    return {
      label: 'D',
      cls: 'bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300',
    };
  }
  return {
    label: 'M',
    cls: 'bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300',
  };
}

export default function ChatPage({
  initialPayload,
  onConsumeInitialPayload,
  activeProjectId,
  initialConversationId,
  liveTaskEvent,
  onActiveConversationChange,
}) {
  const [conversations, setConversations] = useState([]);
  const [activeConvId, setActiveConvId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [prompt, setPrompt] = useState('');
  const [attachments, setAttachments] = useState([]);
  const [isSending, setIsSending] = useState(false);
  const [statusLabel, setStatusLabel] = useState('');
  const [activeTaskId, setActiveTaskId] = useState(null);
  const [modelStatus, setModelStatus] = useState(EMPTY_MODEL_STATUS);
  const [loadingStatus, setLoadingStatus] = useState(false);
  const [attachedWorkspace, setAttachedWorkspace] = useState(null);
  const [conversationWorkspace, setConversationWorkspace] = useState(null);
  const [workspaceUpload, setWorkspaceUpload] = useState(EMPTY_WS_UPLOAD);
  const [showDiffReview, setShowDiffReview] = useState(false);
  const [approvedDeletions, setApprovedDeletions] = useState({});
  const [applyingWs, setApplyingWs] = useState(false);
  const [undoingWs, setUndoingWs] = useState(false);
  const [wsNotice, setWsNotice] = useState('');
  const [error, setError] = useState('');
  const [loadingConvs, setLoadingConvs] = useState(true);
  const abortRef = useRef(null);
  const messagesEndRef = useRef(null);
  const consumedPayloadRef = useRef(null);
  const activeConvIdRef = useRef(null);
  const attachedWorkspaceRef = useRef(null);
  const conversationWorkspaceRef = useRef(null);
  const uploadPromiseRef = useRef(null);
  const restoredConvRef = useRef(false);
  const loadSeqRef = useRef(0);

  useEffect(() => {
    activeConvIdRef.current = activeConvId;
  }, [activeConvId]);

  useEffect(() => {
    attachedWorkspaceRef.current = attachedWorkspace;
  }, [attachedWorkspace]);

  useEffect(() => {
    conversationWorkspaceRef.current = conversationWorkspace;
  }, [conversationWorkspace]);

  const loadConversations = useCallback(async () => {
    setLoadingConvs(true);
    try {
      const list = await api.listConversations(activeProjectId || undefined);
      setConversations(list);
      return list;
    } catch (err) {
      setError(err.message);
      return [];
    } finally {
      setLoadingConvs(false);
    }
  }, [activeProjectId]);

  const loadConversationDetail = useCallback(async (id) => {
    const reqSeq = ++loadSeqRef.current;
    // Immediately switch active target and clear stale messages & token status before fetching
    activeConvIdRef.current = id;
    setActiveConvId(id);
    onActiveConversationChange?.(id);
    setMessages([]);
    setModelStatus(EMPTY_MODEL_STATUS);
    attachedWorkspaceRef.current = null;
    setAttachedWorkspace(null);
    conversationWorkspaceRef.current = null;
    setConversationWorkspace(null);
    setWorkspaceUpload(EMPTY_WS_UPLOAD);
    setShowDiffReview(false);
    setApprovedDeletions({});
    setWsNotice('');
    setLoadingStatus(true);
    setError('');
    try {
      const [detail, st, wsList] = await Promise.all([
        api.getConversation(id),
        api.conversationStatus(id).catch(() => null),
        api.listWorkspaces(id).catch(() => []),
      ]);
      // Ignore stale responses if the user switched conversations or clicked New Chat
      if (loadSeqRef.current !== reqSeq || activeConvIdRef.current !== id) {
        return;
      }
      setMessages(detail.messages || []);
      setModelStatus(st || EMPTY_MODEL_STATUS);
      const alreadySentWsIds = new Set(
        (detail.messages || [])
          .filter((m) => m.role === 'user')
          .flatMap((m) => m.attachments || [])
          .filter((a) => a?.type === 'workspace_folder' && a.workspace_id)
          .map((a) => a.workspace_id)
      );
      const detachedWsId = getDetachedWorkspaceId(id);
      if (Array.isArray(wsList) && wsList.length > 0 && wsList[0].id !== detachedWsId) {
        const wsDetail = await api.getWorkspace(wsList[0].id).catch(() => null);
        if (loadSeqRef.current !== reqSeq || activeConvIdRef.current !== id) {
          return;
        }
        if (wsDetail) {
          // Always restore persistent conversation project context (unless explicitly removed via X)
          conversationWorkspaceRef.current = wsDetail;
          setConversationWorkspace(wsDetail);
          // Only show the chip in the bottom composer if this folder has NOT been sent yet
          if (!alreadySentWsIds.has(wsDetail.id)) {
            attachedWorkspaceRef.current = wsDetail;
            setAttachedWorkspace(wsDetail);
            setWorkspaceUpload({
              status: 'ready',
              name: wsDetail.name,
              fileCount: wsDetail.files?.length || 0,
              error: '',
            });
          }
        }
      }
    } catch (err) {
      if (loadSeqRef.current !== reqSeq) return;
      setModelStatus(EMPTY_MODEL_STATUS);
      setError(err.message);
    } finally {
      if (loadSeqRef.current === reqSeq) {
        setLoadingStatus(false);
      }
    }
  }, []);

  useEffect(() => {
    loadConversations().then((list) => {
      if (
        !restoredConvRef.current &&
        !initialPayload &&
        initialConversationId &&
        !activeConvIdRef.current &&
        Array.isArray(list) &&
        list.some((c) => c.id === initialConversationId)
      ) {
        restoredConvRef.current = true;
        loadConversationDetail(initialConversationId);
      }
    });
  }, [loadConversations, initialConversationId, initialPayload, loadConversationDetail]);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, isSending]);

  // Reflect real-time task progress events scoped to this active conversation
  useEffect(() => {
    if (!liveTaskEvent || !isSending) return;
    const { event, data } = liveTaskEvent;
    if (event === 'plan_created' && data?.steps?.length > 1) {
      setStatusLabel(`Planning ${data.steps.length} steps...`);
    } else if (event === 'task_recovery') {
      setStatusLabel('Automatically recovering from last checkpoint...');
    } else if (event === 'task_running') {
      if (data?.id && !activeTaskId && data?.conversation_id === activeConvId) {
        setActiveTaskId(data.id);
      }
      if (!activeConvId || !data?.conversation_id || data.conversation_id === activeConvId) {
        setStatusLabel(
          data?.progress ? `Working on your request (${data.progress}%)...` : 'Processing...'
        );
      }
    }
  }, [liveTaskEvent, isSending, activeTaskId, activeConvId]);

  const handleNewChat = async () => {
    loadSeqRef.current += 1;
    activeConvIdRef.current = null;
    setActiveConvId(null);
    onActiveConversationChange?.(null);
    setError('');
    setMessages([]);
    setAttachments([]);
    setPrompt('');
    attachedWorkspaceRef.current = null;
    setAttachedWorkspace(null);
    conversationWorkspaceRef.current = null;
    setConversationWorkspace(null);
    setWorkspaceUpload(EMPTY_WS_UPLOAD);
    setShowDiffReview(false);
    setApprovedDeletions({});
    setWsNotice('');
    setLoadingStatus(false);
    setModelStatus(EMPTY_MODEL_STATUS);
  };

  const handleDeleteConversation = async (id, e) => {
    e.stopPropagation();
    try {
      await api.deleteConversation(id);
      setDetachedWorkspaceId(id, null);
      setConversations((prev) => prev.filter((c) => c.id !== id));
      if (activeConvIdRef.current === id) {
        loadSeqRef.current += 1;
        activeConvIdRef.current = null;
        setActiveConvId(null);
        onActiveConversationChange?.(null);
        setMessages([]);
        attachedWorkspaceRef.current = null;
        setAttachedWorkspace(null);
        conversationWorkspaceRef.current = null;
        setConversationWorkspace(null);
        setWorkspaceUpload(EMPTY_WS_UPLOAD);
        setShowDiffReview(false);
        setApprovedDeletions({});
        setWsNotice('');
        setLoadingStatus(false);
        setModelStatus(EMPTY_MODEL_STATUS);
      }
    } catch (err) {
      setError(err.message);
    }
  };

  const handleUploadProjectFolder = useCallback(
    async (fileList) => {
      if (!fileList || fileList.length === 0) return;
      const firstRel = fileList[0].webkitRelativePath || '';
      const folderName = firstRel.includes('/') ? firstRel.split('/')[0] : 'Uploaded Folder';
      const uploadSeq = loadSeqRef.current;

      setError('');
      setWsNotice('');
      setShowDiffReview(false);
      setApprovedDeletions({});
      setWorkspaceUpload({
        status: 'uploading',
        name: folderName,
        fileCount: fileList.length,
        error: '',
      });

      const runUpload = (async () => {
        let convId = activeConvIdRef.current;
        try {
          if (!convId) {
            const created = await api.createConversation({
              title: folderName,
              project_id: activeProjectId || null,
            });
            convId = created.id;
            setConversations((prev) => [created, ...prev]);
            if (loadSeqRef.current !== uploadSeq) return null;
            activeConvIdRef.current = convId;
            setActiveConvId(convId);
            onActiveConversationChange?.(convId);
          }

          const detail = await api.uploadWorkspaceFolder(fileList, folderName, convId);
          if (loadSeqRef.current !== uploadSeq || activeConvIdRef.current !== convId) return null;

          setDetachedWorkspaceId(convId, null);
          attachedWorkspaceRef.current = detail;
          setAttachedWorkspace(detail);
          conversationWorkspaceRef.current = detail;
          setConversationWorkspace(detail);
          setWorkspaceUpload({
            status: 'ready',
            name: detail.name,
            fileCount: detail.files?.length || 0,
            error: '',
          });
          return detail;
        } catch (err) {
          if (loadSeqRef.current !== uploadSeq) return null;
          attachedWorkspaceRef.current = null;
          setAttachedWorkspace(null);
          setWorkspaceUpload({
            status: 'error',
            name: folderName,
            fileCount: fileList.length,
            error: err?.message || 'Project folder upload failed.',
          });
          return null;
        } finally {
          if (uploadPromiseRef.current === runUpload) {
            uploadPromiseRef.current = null;
          }
        }
      })();
      uploadPromiseRef.current = runUpload;
      await runUpload;
    },
    [activeProjectId, onActiveConversationChange]
  );

  const handleRemoveAttachedWorkspace = useCallback(() => {
    const wsId = attachedWorkspaceRef.current?.id || conversationWorkspaceRef.current?.id;
    const convId = activeConvIdRef.current;
    if (convId && wsId) {
      setDetachedWorkspaceId(convId, wsId);
    }
    attachedWorkspaceRef.current = null;
    setAttachedWorkspace(null);
    conversationWorkspaceRef.current = null;
    setConversationWorkspace(null);
    setWorkspaceUpload(EMPTY_WS_UPLOAD);
    setShowDiffReview(false);
    setApprovedDeletions({});
    setWsNotice('');
  }, []);

  const handleApplyWorkspaceChanges = async () => {
    const targetWs = conversationWorkspace || attachedWorkspace;
    if (!targetWs || applyingWs) return;
    setApplyingWs(true);
    setError('');
    setWsNotice('');
    try {
      const delPaths = Object.entries(approvedDeletions)
        .filter(([, ok]) => ok)
        .map(([p]) => p);
      const res = await api.applyWorkspaceChanges(targetWs.id, delPaths, true);
      conversationWorkspaceRef.current = res.workspace;
      setConversationWorkspace(res.workspace);
      if (attachedWorkspaceRef.current?.id === res.workspace.id) {
        attachedWorkspaceRef.current = res.workspace;
        setAttachedWorkspace(res.workspace);
        setWorkspaceUpload({
          status: 'ready',
          name: res.workspace.name,
          fileCount: res.workspace.files?.length || 0,
          error: '',
        });
      }
      setShowDiffReview(false);
      setApprovedDeletions({});
      setWsNotice(res.message);
    } catch (err) {
      setError(err?.message || 'Could not apply changes.');
    } finally {
      setApplyingWs(false);
    }
  };

  const handleRejectWorkspaceChanges = async () => {
    const targetWs = conversationWorkspace || attachedWorkspace;
    if (!targetWs) return;
    setError('');
    setWsNotice('');
    try {
      const res = await api.rejectWorkspaceChanges(targetWs.id);
      conversationWorkspaceRef.current = res.workspace;
      setConversationWorkspace(res.workspace);
      if (attachedWorkspaceRef.current?.id === res.workspace.id) {
        attachedWorkspaceRef.current = res.workspace;
        setAttachedWorkspace(res.workspace);
      }
      setShowDiffReview(false);
      setApprovedDeletions({});
      setWsNotice(res.message);
    } catch (err) {
      setError(err?.message || 'Could not reject changes.');
    }
  };

  const handleUndoWorkspaceChanges = async () => {
    const targetWs = conversationWorkspace || attachedWorkspace;
    if (!targetWs || undoingWs) return;
    setUndoingWs(true);
    setError('');
    setWsNotice('');
    try {
      const res = await api.undoWorkspaceChanges(targetWs.id);
      conversationWorkspaceRef.current = res.workspace;
      setConversationWorkspace(res.workspace);
      if (attachedWorkspaceRef.current?.id === res.workspace.id) {
        attachedWorkspaceRef.current = res.workspace;
        setAttachedWorkspace(res.workspace);
        setWorkspaceUpload({
          status: 'ready',
          name: res.workspace.name,
          fileCount: res.workspace.files?.length || 0,
          error: '',
        });
      }
      setWsNotice(res.message);
    } catch (err) {
      setError(err?.message || 'Nothing to undo.');
    } finally {
      setUndoingWs(false);
    }
  };

  const executeSend = useCallback(
    async (text, files = [], mode = 'auto', forceNew = false, overrideWorkspace = null) => {
      const trimmed = (text || '').trim();
      if (!trimmed || isSending) return;
      setError('');
      setIsSending(true);
      const isImgReq = mode === 'image' || /\b(generate|create|make|render|draw|paint|sketch|illustrate)\b.{0,45}\b(image|picture|photo|illustration|artwork|drawing|painting|logo|poster|wallpaper)\b/i.test(trimmed);
      setStatusLabel(isImgReq ? 'Generating your image...' : 'Understanding your request...');

      let convId = forceNew ? null : activeConvIdRef.current;
      const startSeq = loadSeqRef.current;
      let composerWs = overrideWorkspace || (forceNew ? null : attachedWorkspaceRef.current);
      let contextWs = composerWs || (forceNew ? null : conversationWorkspaceRef.current);
      let contextWsId = contextWs?.id ?? null;
      const includeWsAttachment = Boolean(composerWs);
      try {
        // If a folder upload is still completing on this conversation, wait for it so
        // both the saved workspace_id and message are sent together in the same request.
        if (!forceNew && !overrideWorkspace && uploadPromiseRef.current) {
          await uploadPromiseRef.current;
          convId = activeConvIdRef.current;
          composerWs = attachedWorkspaceRef.current;
          contextWs = composerWs || conversationWorkspaceRef.current;
          contextWsId = contextWs?.id ?? null;
        }
        if (!convId) {
          setModelStatus(EMPTY_MODEL_STATUS);
          const created = await api.createConversation({
            title: contextWs?.name || 'New Conversation',
            project_id: activeProjectId || null,
          });
          convId = created.id;
          setConversations((prev) => [created, ...prev]);
          if (loadSeqRef.current !== startSeq) {
            return;
          }
          activeConvIdRef.current = convId;
          setActiveConvId(convId);
          onActiveConversationChange?.(convId);
        }

        const optimisticUserMsg = {
          id: `temp-${Date.now()}`,
          role: 'user',
          content: trimmed,
          attachments: [
            ...files.map((f) => ({
              type: 'file',
              file_id: f.id,
              name: f.original_name,
              url: f.download_url,
            })),
            ...(composerWs
              ? [
                  {
                    type: 'workspace_folder',
                    workspace_id: composerWs.id,
                    file_id: composerWs.id,
                    name: composerWs.name,
                    file_count: composerWs.files?.length || 0,
                    url: `/api/v1/workspaces/${composerWs.id}/download`,
                  },
                ]
              : []),
          ],
          status: 'completed',
        };
        setMessages((prev) => [...prev, optimisticUserMsg]);

        const controller = new AbortController();
        abortRef.current = controller;

        const resp = await api.sendMessage(
          convId,
          {
            content: trimmed,
            attachment_ids: files.map((f) => f.id),
            workspace_id: contextWsId,
            include_workspace_attachment: Boolean(composerWs),
            mode,
          },
          controller.signal
        );

        setConversations((prev) =>
          prev.map((c) => (c.id === resp.conversation.id ? resp.conversation : c))
        );
        // Only apply response & status to the active view if the user is still on this conversation
        if (loadSeqRef.current === startSeq && activeConvIdRef.current === convId) {
          setActiveTaskId(resp.task_id || null);
          if (resp.model_status) {
            setModelStatus(resp.model_status);
          }
          setMessages((prev) => [
            ...prev.filter((m) => m.id !== optimisticUserMsg.id),
            resp.user_message,
            resp.assistant_message,
          ]);
          // Preserve persistent conversationWorkspace for follow-up messages!
          if (contextWs) {
            setDetachedWorkspaceId(convId, null);
            conversationWorkspaceRef.current = contextWs;
            setConversationWorkspace(contextWs);
          }
          // Clear ONLY the temporary composer attachment chip after successful submission.
          if (includeWsAttachment && attachedWorkspaceRef.current?.id === composerWs?.id) {
            attachedWorkspaceRef.current = null;
            setAttachedWorkspace(null);
            setWorkspaceUpload(EMPTY_WS_UPLOAD);
          }
          // If the AI staged edits on the persistent workspace, refresh its metadata
          // WITHOUT re-adding the folder chip back into the bottom composer.
          const wsArtifact = (resp.assistant_message?.artifacts || []).find(
            (a) => a?.type === 'workspace_changes' && a.workspace_id
          );
          if (wsArtifact?.workspace_id) {
            api
              .getWorkspace(wsArtifact.workspace_id)
              .then((wsDetail) => {
                if (loadSeqRef.current === startSeq && activeConvIdRef.current === convId) {
                  conversationWorkspaceRef.current = wsDetail;
                  setConversationWorkspace(wsDetail);
                }
              })
              .catch(() => {});
          }
        }
      } catch (err) {
        if (overrideWorkspace) {
          attachedWorkspaceRef.current = overrideWorkspace;
          setAttachedWorkspace(overrideWorkspace);
          conversationWorkspaceRef.current = overrideWorkspace;
          setConversationWorkspace(overrideWorkspace);
          setWorkspaceUpload({
            status: 'ready',
            name: overrideWorkspace.name,
            fileCount: overrideWorkspace.files?.length || 0,
            error: '',
          });
        }
        if (err.name === 'AbortError') {
          if (activeConvIdRef.current === convId) {
            setMessages((prev) => [
              ...prev,
              {
                id: `cancel-${Date.now()}`,
                role: 'assistant',
                status: 'cancelled',
                error_message: 'You stopped this task before it finished.',
              },
            ]);
          }
        } else if (activeConvIdRef.current === convId || !convId) {
          setError(err.message || 'Could not process your request.');
        }
      } finally {
        setIsSending(false);
        setStatusLabel('');
        setActiveTaskId(null);
        abortRef.current = null;
      }
    },
    [activeConvId, activeProjectId, isSending]
  );

  // Handle prompt submitted directly from Home Dashboard (StrictMode-safe)
  useEffect(() => {
    if (!initialPayload || consumedPayloadRef.current === initialPayload) return;
    consumedPayloadRef.current = initialPayload;
    const { text, attachments: initFiles, mode, workspace: initWorkspace } = initialPayload;
    onConsumeInitialPayload?.();
    if (text) {
      executeSend(text, initFiles || [], mode || 'auto', true, initWorkspace || null);
    }
  }, [initialPayload, onConsumeInitialPayload, executeSend]);

  const handleStop = async () => {
    if (activeTaskId) {
      try {
        await api.cancelTask(activeTaskId);
      } catch {
        // Fallback to aborting fetch
      }
    }
    if (abortRef.current) {
      abortRef.current.abort();
    }
  };

  const handleSendClick = () => {
    const text = prompt;
    const files = attachments;
    setPrompt('');
    setAttachments([]);
    executeSend(text, files, 'auto');
  };

  return (
    <div className="flex h-full overflow-hidden">
      {/* Conversation list sidebar */}
      <div className="hidden md:flex w-64 shrink-0 flex-col border-r border-slate-200/80 dark:border-slate-800 bg-slate-50/50 dark:bg-slate-950/60">
        <div className="p-3 border-b border-slate-200/70 dark:border-slate-800">
          <button
            type="button"
            onClick={handleNewChat}
            className="w-full flex items-center justify-center gap-2 rounded-xl ascen-gradient px-3 py-2.5 text-xs font-semibold text-white shadow-soft hover:opacity-95 transition-opacity"
          >
            <Plus className="h-4 w-4" />
            New Chat
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-2 space-y-1">
          {loadingConvs ? (
            <div className="p-4 text-center text-xs text-slate-400">Loading chats...</div>
          ) : conversations.length === 0 ? (
            <div className="p-4 text-center text-xs text-slate-400">
              No conversations yet. Start a new chat above.
            </div>
          ) : (
            conversations.map((conv) => (
              <div
                key={conv.id}
                onClick={() => loadConversationDetail(conv.id)}
                className={`group flex items-center justify-between gap-2 rounded-xl px-3 py-2.5 cursor-pointer transition-colors ${
                  activeConvId === conv.id
                    ? 'bg-white dark:bg-slate-800 border border-blue-200/70 dark:border-violet-500/30 shadow-sm text-slate-900 dark:text-white'
                    : 'text-slate-600 dark:text-slate-400 hover:bg-white/80 dark:hover:bg-slate-900'
                }`}
              >
                <div className="flex items-center gap-2 min-w-0">
                  <MessageSquare className="h-3.5 w-3.5 shrink-0 text-blue-500" />
                  <span className="truncate text-xs font-medium">{conv.title}</span>
                </div>
                <button
                  type="button"
                  onClick={(e) => handleDeleteConversation(conv.id, e)}
                  className="opacity-0 group-hover:opacity-100 rounded p-1 text-slate-400 hover:text-rose-500 transition-opacity"
                  aria-label="Delete conversation"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))
          )}
        </div>
      </div>

      {/* Active chat canvas */}
      <div className="flex flex-1 flex-col h-full overflow-hidden bg-white dark:bg-slate-950">
        {/* Top bar */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200/80 dark:border-slate-800 px-5 py-3">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="truncate text-sm font-semibold text-slate-800 dark:text-slate-100">
              {conversations.find((c) => c.id === activeConvId)?.title || 'New Chat'}
            </div>
            {conversationWorkspace && !attachedWorkspace && (
              <div
                data-testid="conversation-context-pill"
                className="inline-flex items-center gap-1.5 rounded-full border border-sky-200/80 dark:border-slate-700 bg-sky-50/70 dark:bg-slate-900 px-2.5 py-0.5 text-[11px] font-medium text-slate-700 dark:text-slate-200 max-w-[260px]"
              >
                <Folder className="h-3 w-3 shrink-0 text-violet-600 dark:text-violet-400" />
                <span className="truncate">{conversationWorkspace.name}</span>
                <span className="shrink-0 text-slate-500 dark:text-slate-400">
                  · {conversationWorkspace.files?.length || 0} files
                </span>
                {conversationWorkspace.staged_changes?.status === 'pending' && (
                  <>
                    <button
                      type="button"
                      onClick={() => setShowDiffReview((v) => !v)}
                      className="shrink-0 font-semibold text-amber-700 dark:text-amber-300 hover:underline"
                    >
                      Review
                    </button>
                    <button
                      type="button"
                      disabled={applyingWs}
                      onClick={handleApplyWorkspaceChanges}
                      className="shrink-0 font-semibold text-emerald-700 dark:text-emerald-300 hover:underline disabled:opacity-50"
                    >
                      Apply
                    </button>
                    <button
                      type="button"
                      onClick={handleRejectWorkspaceChanges}
                      className="shrink-0 font-semibold text-rose-600 dark:text-rose-400 hover:underline"
                    >
                      Reject
                    </button>
                  </>
                )}
                {conversationWorkspace.can_undo &&
                  conversationWorkspace.staged_changes?.status !== 'pending' && (
                    <button
                      type="button"
                      disabled={undoingWs}
                      onClick={handleUndoWorkspaceChanges}
                      className="shrink-0 font-medium text-blue-600 dark:text-sky-300 hover:underline disabled:opacity-50"
                    >
                      Undo
                    </button>
                  )}
                <button
                  type="button"
                  onClick={handleRemoveAttachedWorkspace}
                  className="shrink-0 rounded-full p-0.5 text-slate-400 hover:text-slate-700 dark:hover:text-white"
                  aria-label="Remove project context from conversation"
                  title="Remove project context from conversation"
                  data-testid="remove-conversation-context"
                >
                  <X className="h-3 w-3" />
                </button>
              </div>
            )}
          </div>
          <button
            type="button"
            onClick={handleNewChat}
            className="md:hidden inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1 text-xs font-medium text-slate-600 dark:text-slate-300"
          >
            <Plus className="h-3.5 w-3.5" />
            New
          </button>
        </div>

        {/* Messages stream */}
        <div className="flex-1 overflow-y-auto px-4 py-6 sm:px-8">
          <div className="mx-auto max-w-3xl space-y-5">
            {messages.length === 0 && !isSending && (
              <div className="py-16 text-center space-y-2">
                <h2 className="text-xl font-semibold text-slate-800 dark:text-slate-100">
                  How can I help you today?
                </h2>
                <p className="text-sm text-slate-500 dark:text-slate-400">
                  Ask a question, upload files to analyze, or request a step-by-step plan.
                </p>
              </div>
            )}

            {messages.map((msg) => (
              <MessageBubble key={msg.id} message={msg} />
            ))}

            {isSending && (
              <div className="flex items-center gap-2.5 rounded-2xl bg-sky-50/70 dark:bg-slate-900 border border-sky-200/60 dark:border-slate-800 px-4 py-3 text-xs font-medium text-blue-700 dark:text-violet-300 w-fit">
                <Loader2 className="h-4 w-4 animate-spin" />
                <span>{statusLabel || 'Working on your request...'}</span>
              </div>
            )}

            {error && (
              <div className="rounded-2xl border border-rose-200 dark:border-rose-800/60 bg-rose-50 dark:bg-rose-950/30 px-4 py-3 text-xs text-rose-700 dark:text-rose-300">
                {error}
              </div>
            )}

            <div ref={messagesEndRef} />
          </div>
        </div>

        {/* Composer */}
        <div className="border-t border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-950 px-4 py-4 sm:px-8">
          <div className="mx-auto max-w-3xl space-y-2">
            {(() => {
              const hasWorkspaceBar = workspaceUpload.status !== 'idle' || attachedWorkspace;
              const activeContextWs = conversationWorkspace || attachedWorkspace;
              const pendingStaged =
                activeContextWs?.staged_changes?.status === 'pending'
                  ? activeContextWs.staged_changes
                  : null;
              const pendingCount = pendingStaged?.edits?.length || 0;
              const displayName = attachedWorkspace?.name || workspaceUpload.name || 'Project Folder';
              const displayCount =
                workspaceUpload.status === 'uploading'
                  ? workspaceUpload.fileCount
                  : attachedWorkspace?.files?.length ?? workspaceUpload.fileCount;

              const workspaceHeaderChip = hasWorkspaceBar ? (
                <div
                  data-testid="workspace-status-bar"
                  className={`flex items-start sm:items-center justify-between gap-2 rounded-2xl border px-3 py-2 text-xs ${
                    workspaceUpload.status === 'error'
                      ? 'border-rose-200 dark:border-rose-800/60 bg-rose-50/70 dark:bg-rose-950/30 text-rose-700 dark:text-rose-300'
                      : pendingStaged
                      ? 'border-amber-200 dark:border-amber-800/60 bg-amber-50/60 dark:bg-amber-950/20 text-slate-800 dark:text-slate-100'
                      : 'border-sky-200/80 dark:border-slate-700 bg-sky-50/50 dark:bg-slate-800/70 text-slate-700 dark:text-slate-200'
                  }`}
                >
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1 min-w-0 flex-1">
                    {workspaceUpload.status === 'uploading' ? (
                      <Loader2 className="h-4 w-4 shrink-0 animate-spin text-violet-600 dark:text-violet-400" />
                    ) : workspaceUpload.status === 'error' ? (
                      <AlertCircle className="h-4 w-4 shrink-0 text-rose-600 dark:text-rose-400" />
                    ) : (
                      <Folder className="h-4 w-4 shrink-0 text-violet-600 dark:text-violet-400" />
                    )}
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="truncate max-w-[180px] sm:max-w-[260px] font-semibold">
                          {displayName}
                        </span>
                        {workspaceUpload.status === 'uploading' && (
                          <span className="text-[11px] font-medium text-violet-700 dark:text-violet-300">
                            Uploading...
                          </span>
                        )}
                        {workspaceUpload.status === 'ready' && !pendingStaged && (
                          <span className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-700 dark:text-emerald-300">
                            <CheckCircle2 className="h-3 w-3" />
                            Attached
                          </span>
                        )}
                        {pendingStaged && (
                          <span className="rounded-md bg-amber-100 dark:bg-amber-950/70 px-1.5 py-0.5 text-[11px] font-semibold text-amber-800 dark:text-amber-300">
                            {pendingCount} pending {pendingCount === 1 ? 'change' : 'changes'}
                          </span>
                        )}
                      </div>
                      <div className="text-[11px] text-slate-500 dark:text-slate-400">
                        {displayCount} {displayCount === 1 ? 'file' : 'files'}
                        {workspaceUpload.status === 'error' && workspaceUpload.error
                          ? ` · Failed: ${workspaceUpload.error}`
                          : ''}
                      </div>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center justify-end gap-1.5 shrink-0">
                    {pendingStaged && (
                      <>
                        <button
                          type="button"
                          onClick={() => setShowDiffReview((v) => !v)}
                          className="inline-flex items-center gap-1 rounded-lg border border-amber-300/80 dark:border-amber-700 bg-white dark:bg-slate-800 px-2 py-1 text-[11px] font-semibold text-amber-800 dark:text-amber-300 hover:bg-amber-50 dark:hover:bg-slate-700"
                        >
                          <FileDiff className="h-3 w-3" />
                          Review
                        </button>
                        <button
                          type="button"
                          disabled={applyingWs}
                          onClick={handleApplyWorkspaceChanges}
                          className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 hover:bg-emerald-700 px-2 py-1 text-[11px] font-semibold text-white disabled:opacity-60"
                        >
                          {applyingWs ? (
                            <Loader2 className="h-3 w-3 animate-spin" />
                          ) : (
                            <Check className="h-3 w-3" />
                          )}
                          Apply
                        </button>
                        <button
                          type="button"
                          onClick={handleRejectWorkspaceChanges}
                          className="inline-flex items-center gap-1 rounded-lg border border-rose-200 dark:border-rose-800 bg-white dark:bg-slate-800 px-2 py-1 text-[11px] font-semibold text-rose-700 dark:text-rose-300 hover:bg-rose-50 dark:hover:bg-rose-950/40"
                        >
                          <X className="h-3 w-3" />
                          Reject
                        </button>
                      </>
                    )}
                    {attachedWorkspace?.can_undo && workspaceUpload.status === 'ready' && (
                      <button
                        type="button"
                        disabled={undoingWs}
                        onClick={handleUndoWorkspaceChanges}
                        className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 px-2 py-1 text-[11px] font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-700 disabled:opacity-60"
                      >
                        <Undo2 className="h-3 w-3" />
                        Undo
                      </button>
                    )}
                    {attachedWorkspace && workspaceUpload.status === 'ready' && (
                      <a
                        href={api.downloadWorkspaceUrl(attachedWorkspace.id)}
                        download
                        className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 px-2 py-1 text-[11px] font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-700"
                        title="Download project ZIP"
                      >
                        <Download className="h-3 w-3" />
                        <span className="hidden sm:inline">ZIP</span>
                      </a>
                    )}
                    {workspaceUpload.status !== 'uploading' && (
                      <button
                        type="button"
                        onClick={handleRemoveAttachedWorkspace}
                        className="inline-flex items-center justify-center rounded-lg p-1 text-slate-400 hover:text-slate-700 hover:bg-white/80 dark:hover:text-white dark:hover:bg-slate-700 transition-colors"
                        aria-label="Remove project folder"
                        title="Remove folder from chat"
                        data-testid="remove-attached-folder"
                      >
                        <X className="h-4 w-4" />
                      </button>
                    )}
                  </div>
                </div>
              ) : null;

              return (
                <>
                  {showDiffReview && pendingStaged && (
                    <div className="max-h-60 overflow-y-auto rounded-2xl border border-amber-200 dark:border-amber-800/60 bg-slate-50 dark:bg-slate-900 p-3 space-y-2.5 text-xs">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-semibold text-slate-800 dark:text-slate-100">
                          Review Pending Changes ({pendingCount})
                        </span>
                        <button
                          type="button"
                          onClick={() => setShowDiffReview(false)}
                          className="rounded p-0.5 text-slate-400 hover:text-slate-700 dark:hover:text-white"
                          aria-label="Close diff review"
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </div>
                      {(pendingStaged.edits || []).map((edit) => {
                        const badge = editBadge(edit.action);
                        return (
                          <div
                            key={edit.path}
                            className="overflow-hidden rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5 border-b border-slate-100 dark:border-slate-800">
                              <div className="flex items-center gap-2 min-w-0">
                                <span
                                  className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-bold ${badge.cls}`}
                                >
                                  {badge.label}
                                </span>
                                <span className="truncate font-mono text-[11px] text-slate-700 dark:text-slate-200">
                                  {edit.path}
                                </span>
                              </div>
                              {edit.action === 'delete' && (
                                <label className="inline-flex items-center gap-1.5 text-[11px] text-rose-600 dark:text-rose-400 cursor-pointer">
                                  <input
                                    type="checkbox"
                                    checked={Boolean(approvedDeletions[edit.path])}
                                    onChange={(e) =>
                                      setApprovedDeletions((prev) => ({
                                        ...prev,
                                        [edit.path]: e.target.checked,
                                      }))
                                    }
                                    className="rounded border-rose-300"
                                  />
                                  Approve delete
                                </label>
                              )}
                            </div>
                            {edit.diff && (
                              <pre className="max-h-36 overflow-auto bg-slate-950 p-2 font-mono text-[11px] leading-4 text-slate-200">
                                {edit.diff.split('\n').map((line, idx) => {
                                  let cls = 'text-slate-300';
                                  if (line.startsWith('+') && !line.startsWith('+++')) {
                                    cls = 'text-emerald-300 bg-emerald-950/50';
                                  } else if (line.startsWith('-') && !line.startsWith('---')) {
                                    cls = 'text-rose-300 bg-rose-950/50';
                                  } else if (line.startsWith('@@')) {
                                    cls = 'text-sky-300';
                                  }
                                  return (
                                    <div key={idx} className={cls}>
                                      {line || ' '}
                                    </div>
                                  );
                                })}
                              </pre>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}

                  {wsNotice && (
                    <div className="flex items-center justify-between gap-2 rounded-xl border border-emerald-200 dark:border-emerald-800/60 bg-emerald-50/70 dark:bg-emerald-950/30 px-3 py-1.5 text-[11px] text-emerald-700 dark:text-emerald-300">
                      <span>{wsNotice}</span>
                      <button
                        type="button"
                        onClick={() => setWsNotice('')}
                        className="rounded p-0.5 hover:opacity-75"
                        aria-label="Dismiss notice"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    </div>
                  )}

                  <PromptComposer
                    value={prompt}
                    onChange={setPrompt}
                    onSend={handleSendClick}
                    onStop={handleStop}
                    attachments={attachments}
                    onAddAttachments={(files) => setAttachments((prev) => [...prev, ...files])}
                    onRemoveAttachment={(id) =>
                      setAttachments((prev) => prev.filter((f) => f.id !== id))
                    }
                    onUploadProjectFolder={handleUploadProjectFolder}
                    folderUploading={workspaceUpload.status === 'uploading'}
                    headerSlot={workspaceHeaderChip}
                    isLoading={isSending}
                    placeholder="Write a message..."
                  />
                </>
              );
            })()}
            <AIStatusPanel status={modelStatus} isLoading={isSending || loadingStatus} />
          </div>
        </div>
      </div>
    </div>
  );
}
