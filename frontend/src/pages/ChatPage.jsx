import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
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
import { AgentActivityTimeline } from '../components/AgentActivityTimeline';
import AIStatusPanel, { EMPTY_MODEL_STATUS } from '../components/AIStatusPanel';
import BlueprintPreviewModal from '../components/BlueprintPreviewModal';
import GenerationProgress from '../components/GenerationProgress';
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

const CONTEXT_REF_RE = /\b(this|that|it|above|previous|last|same|explanation|answer|topic|difference|summary|content)\b/i;

function stripMarkdownForVisualPrompt(text) {
  return String(text || '')
    .replace(/```[\s\S]*?```/g, ' ') // drop code & mermaid blocks
    .replace(/^\s*\|.*\|\s*$/gm, ' ') // drop markdown table separator/rows noise
    .replace(/https?:\/\/\S+/g, ' ')
    .replace(/[#*_`>~]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

function buildContextualImagePrompt(rawPrompt, messages) {
  const trimmed = String(rawPrompt || '').trim();
  const isVagueRef =
    CONTEXT_REF_RE.test(trimmed) &&
    trimmed.split(/\s+/).length <= 12;
  if (!isVagueRef || !Array.isArray(messages) || messages.length === 0) {
    return trimmed;
  }

  let lastUser = null;
  let lastAssistant = null;
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (!m || m.status === 'failed' || m.status === 'cancelled') continue;
    const text = (m.content || '').trim();
    if (!text) continue;
    if (!lastAssistant && m.role === 'assistant') lastAssistant = text;
    else if (!lastUser && m.role === 'user') lastUser = text;
    if (lastUser && lastAssistant) break;
  }

  if (!lastUser && !lastAssistant) return trimmed;

  const topic = stripMarkdownForVisualPrompt(lastUser || '')
    .replace(/^(?:please\s+)?(?:give\s+me|tell\s+me|explain|show\s+me|what\s+is|describe)\s+(?:the\s+|a\s+)?/i, '')
    .replace(/[?.!]+$/g, '')
    .slice(0, 100)
    .trim();

  // Pull ONLY short, clean concept names/headings (never raw table rows or `:---:` separators)
  const rawLines = String(lastAssistant || '')
    .replace(/```[\s\S]*?```/g, '\n')
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && !/^\|[\s:|-]+\|?$/.test(l) && !/[:|-]{3,}/.test(l));

  const labels = [];
  const seen = new Set();
  const pushLabel = (val) => {
    const clean = String(val || '')
      .replace(/[#*_`>~]+/g, '')
      .replace(/^\d+[.)]\s*/, '')
      .replace(/\s*\((?:the\s+)?[^)]{1,24}\)\s*$/i, '')
      .replace(/\s+/g, ' ')
      .trim();
    const low = clean.toLowerCase();
    if (!clean || clean.length < 2 || clean.length > 42) return;
    if (/^(feature|comparison table|to understand|here is|summary|note|focus|example|key distinctions|visualization)/i.test(low)) return;
    if (seen.has(low)) return;
    seen.add(low);
    labels.push(clean);
  };

  for (const line of rawLines) {
    if (labels.length >= 4) break;
    if (line.startsWith('|')) {
      // Only take table header names (skip body sentences)
      if (labels.length === 0) {
        const cols = line.split('|').map((c) => c.trim()).filter(Boolean);
        cols.forEach(pushLabel);
      }
      continue;
    }
    const boldMatches = line.match(/\*\*([^*]{2,36})\*\*/g);
    if (boldMatches && boldMatches.length <= 2) {
      boldMatches.forEach((bm) => pushLabel(bm.replace(/\*\*/g, '')));
      continue;
    }
    if (line.startsWith('#')) {
      pushLabel(line);
    }
  }

  const labelStr = labels.length ? ` (${labels.slice(0, 4).join(', ')})` : '';
  return (
    `Clean, modern minimalist flat vector illustration representing ${topic || 'the topic'}${labelStr}. ` +
    'Symbolic visual icons, clear hierarchy, layered geometric composition, vibrant balanced colors, purely visual, no text, no words, no letters, no captions, no tables.'
  ).slice(0, 420);
}

export default function ChatPage({
  initialPayload,
  onConsumeInitialPayload,
  initialConversationId,
  liveTaskEvent,
  onActiveConversationChange,
  onOpenImageStudio,
  onOpenWorkspace,
}) {
  const [conversations, setConversations] = useState([]);
  const [activeConvId, setActiveConvId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [prompt, setPrompt] = useState('');
  const [attachments, setAttachments] = useState([]);
  const [isSending, setIsSending] = useState(false);
  const [isStreaming, setIsStreaming] = useState(false);
  const [liveAgentTrace, setLiveAgentTrace] = useState(null);
  const [streamEnabled, setStreamEnabled] = useState(() => {
    try {
      const raw = localStorage.getItem('ascen_chat_streaming');
      return raw === null ? true : raw === 'true';
    } catch {
      return true;
    }
  });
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
  const [blueprintDraft, setBlueprintDraft] = useState(null);
  const [editingMessageId, setEditingMessageId] = useState(null);
  const [editError, setEditError] = useState('');
  const [isEditSubmitting, setIsEditSubmitting] = useState(false);
  const [loadingConvs, setLoadingConvs] = useState(true);
  const [loadingMessages, setLoadingMessages] = useState(false);
  const abortRef = useRef(null);
  const editSubmitLockRef = useRef(false);
  const messagesContainerRef = useRef(null);
  const scrollModeRef = useRef('none'); // 'none' | 'instant' | 'smooth'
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
      const list = await api.listConversations();
      setConversations(list);
      return list;
    } catch (err) {
      setError(err.message);
      return [];
    } finally {
      setLoadingConvs(false);
    }
  }, []);

  const loadConversationDetail = useCallback(async (id) => {
    const reqSeq = ++loadSeqRef.current;
    // Immediately switch active target and clear stale messages & token status before fetching
    activeConvIdRef.current = id;
    setActiveConvId(id);
    onActiveConversationChange?.(id);
    scrollModeRef.current = 'instant';
    setMessages([]);
    setLoadingMessages(true);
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
    setEditingMessageId(null);
    setEditError('');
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
      scrollModeRef.current = 'instant';
      setMessages(detail.messages || []);
      setLoadingMessages(false);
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
        setLoadingMessages(false);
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

  useLayoutEffect(() => {
    const container = messagesContainerRef.current;
    const mode = scrollModeRef.current;
    if (!container || mode === 'none') return;
    if (mode === 'instant') {
      container.scrollTop = container.scrollHeight;
    } else if (mode === 'smooth') {
      container.scrollTo({ top: container.scrollHeight, behavior: 'smooth' });
    }
    scrollModeRef.current = 'none';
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
    setEditingMessageId(null);
    setEditError('');
    setError('');
    scrollModeRef.current = 'none';
    setMessages([]);
    setLoadingMessages(false);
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
        scrollModeRef.current = 'none';
        setMessages([]);
        setLoadingMessages(false);
        attachedWorkspaceRef.current = null;
        setAttachedWorkspace(null);
        conversationWorkspaceRef.current = null;
        setConversationWorkspace(null);
        setWorkspaceUpload(EMPTY_WS_UPLOAD);
        setShowDiffReview(false);
        setApprovedDeletions({});
        setWsNotice('');
        setEditingMessageId(null);
        setEditError('');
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
    [onActiveConversationChange]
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
    async (text, files = [], mode = 'auto', forceNew = false, overrideWorkspace = null, options = {}) => {
      const trimmed = (text || '').trim();
      if (!trimmed || isSending) return;
      const isImgReq = mode === 'image' || /\b(generate|create|make|render|draw|paint|sketch|illustrate)\b.{0,45}\b(image|picture|photo|illustration|artwork|drawing|painting|logo|poster|wallpaper)\b/i.test(trimmed);
      if (isImgReq && onOpenImageStudio) {
        onOpenImageStudio(buildContextualImagePrompt(trimmed, messages));
        return;
      }
      setError('');
      scrollModeRef.current = 'smooth';
      setIsSending(true);
      const isDocReq = !isImgReq && /\b(generate|create|make|export|convert|save|produce|build|prepare|package|bundle)\b.{0,65}\b(pdf|docx|word\s+doc|pptx|powerpoint|presentation|slides?|xlsx|excel|spreadsheet|csv|markdown|txt|text\s+file|zip|archive)\b/i.test(trimmed);
      setStatusLabel(
        isImgReq
          ? 'Generating your image...'
          : isDocReq
          ? 'Generating your document...'
          : 'Understanding your request...'
      );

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
        scrollModeRef.current = 'smooth';
        setMessages((prev) => [...prev, optimisticUserMsg]);

        const controller = new AbortController();
        abortRef.current = controller;

        const msgPayload = {
          content: trimmed,
          attachment_ids: files.map((f) => f.id),
          workspace_id: contextWsId,
          include_workspace_attachment: Boolean(composerWs),
          mode,
          allow_network: Boolean(options?.allowNetwork),
        };
        const hasMediaUpload = files.some((f) =>
          (f.mime_type || '').startsWith('image/') ||
          (f.mime_type || '').startsWith('audio/') ||
          (f.mime_type || '').startsWith('video/')
        );
        const shouldTryStream =
          streamEnabled &&
          !hasMediaUpload &&
          !isImgReq &&
          !isDocReq &&
          mode !== 'image' &&
          mode !== 'analyze' &&
          typeof api.streamMessage === 'function';

        let resp = null;
        let activeStreamMsgId = null;
        let streamFailedGracefully = false;

        if (shouldTryStream) {
          setIsStreaming(true);
          setLiveAgentTrace(null);
          setStatusLabel(contextWs ? 'Inspecting workspace...' : 'Streaming response...');
          try {
            const streamResult = await api.streamMessage(convId, msgPayload, {
              signal: controller.signal,
              onEvent: (eventName, data) => {
                if (loadSeqRef.current !== startSeq || activeConvIdRef.current !== convId) return;
                if (eventName === 'start' && data?.mode === 'stream' && data?.message_id) {
                  activeStreamMsgId = data.message_id;
                  scrollModeRef.current = 'smooth';
                  setMessages((prev) => {
                    const withoutOpt = prev.filter((m) => m.id !== optimisticUserMsg.id);
                    const nextUser = data.user_message || optimisticUserMsg;
                    return [
                      ...withoutOpt,
                      nextUser,
                      {
                        id: activeStreamMsgId,
                        role: 'assistant',
                        content: '',
                        artifacts: [],
                        status: 'completed',
                      },
                    ];
                  });
                } else if (eventName === 'agent_plan' && Array.isArray(data?.steps)) {
                  setStatusLabel('Working through plan...');
                  setLiveAgentTrace((prev) => ({
                    steps: data.steps,
                    tool_calls: prev?.tool_calls || [],
                    had_errors: Boolean(prev?.had_errors),
                  }));
                } else if (eventName === 'agent_tool_call' && data?.tool) {
                  setStatusLabel(`Running ${data.tool}...`);
                  setLiveAgentTrace((prev) => {
                    const existing = prev?.tool_calls || [];
                    return {
                      steps: prev?.steps || [],
                      tool_calls: [
                        ...existing,
                        {
                          call_id: data.call_id,
                          tool: data.tool,
                          status: 'running',
                          parallel: Boolean(data.parallel),
                          summary: 'Running...',
                        },
                      ],
                      had_errors: Boolean(prev?.had_errors),
                    };
                  });
                } else if (eventName === 'agent_tool_result' && data?.tool) {
                  setLiveAgentTrace((prev) => {
                    const list = Array.isArray(prev?.tool_calls) ? [...prev.tool_calls] : [];
                    const idx = data.call_id
                      ? list.findIndex((c) => c.call_id === data.call_id)
                      : -1;
                    const updated = {
                      call_id: data.call_id,
                      tool: data.tool,
                      status: data.ok === false ? 'error' : 'done',
                      ok: data.ok !== false,
                      summary: data.summary || '',
                      duration_ms: data.duration_ms,
                      parallel: Boolean(data.parallel),
                    };
                    if (idx >= 0) list[idx] = updated;
                    else list.push(updated);
                    return {
                      steps: prev?.steps || [],
                      tool_calls: list,
                      had_errors: list.some((c) => c.ok === false),
                    };
                  });
                } else if (eventName === 'chunk' && data?.delta && data?.message_id) {
                  scrollModeRef.current = 'smooth';
                  setMessages((prev) =>
                    prev.map((m) =>
                      m.id === data.message_id
                        ? { ...m, content: `${m.content || ''}${data.delta}` }
                        : m
                    )
                  );
                } else if (eventName === 'error') {
                  streamFailedGracefully = true;
                  const errText = data?.error || 'Streaming interrupted before completion.';
                  if (data?.assistant_message) {
                    setMessages((prev) =>
                      prev.map((m) => (m.id === data.assistant_message.id ? data.assistant_message : m))
                    );
                  } else if (activeStreamMsgId) {
                    setMessages((prev) =>
                      prev.map((m) =>
                        m.id === activeStreamMsgId
                          ? { ...m, status: 'failed', error_message: errText }
                          : m
                      )
                    );
                  } else {
                    setError(errText);
                  }
                }
              },
            });
            if (streamResult?.done) {
              resp = streamResult.done;
            }
          } catch (streamErr) {
            if (streamErr?.name === 'AbortError') {
              throw streamErr;
            }
            if (streamErr?.canFallback && !activeStreamMsgId) {
              setIsStreaming(false);
              resp = await api.sendMessage(convId, msgPayload, controller.signal);
            } else {
              throw streamErr;
            }
          } finally {
            setIsStreaming(false);
          }
        } else {
          resp = await api.sendMessage(convId, msgPayload, controller.signal);
        }

        if (streamFailedGracefully && !resp) {
          return;
        }
        if (!resp) {
          return;
        }

        setConversations((prev) =>
          prev.map((c) => (c.id === resp.conversation.id ? resp.conversation : c))
        );
        // Only apply response & status to the active view if the user is still on this conversation
        if (loadSeqRef.current === startSeq && activeConvIdRef.current === convId) {
          setActiveTaskId(resp.task_id || null);
          if (resp.model_status) {
            setModelStatus(resp.model_status);
          }
          scrollModeRef.current = 'smooth';
          setMessages((prev) => {
            const cleaned = prev.filter(
              (m) =>
                m.id !== optimisticUserMsg.id &&
                m.id !== activeStreamMsgId &&
                m.id !== resp.user_message?.id &&
                m.id !== resp.assistant_message?.id
            );
            return [...cleaned, resp.user_message, resp.assistant_message];
          });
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
            scrollModeRef.current = 'smooth';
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
          const msg = err.message || 'Could not process your request.';
          setError(msg);
          if (convId) {
            scrollModeRef.current = 'smooth';
            setMessages((prev) => [
              ...prev,
              {
                id: `err-${Date.now()}`,
                role: 'assistant',
                status: 'failed',
                error_message: `${msg} Please retry if this request was interrupted.`,
              },
            ]);
          }
        }
      } finally {
        setIsSending(false);
        setIsStreaming(false);
        setLiveAgentTrace(null);
        setStatusLabel('');
        setActiveTaskId(null);
        abortRef.current = null;
      }
    },
    [activeConvId, isSending, streamEnabled, onOpenImageStudio, messages]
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

  const handleStartEdit = useCallback(
    (msg) => {
      if (isSending || editSubmitLockRef.current || !msg || msg.role !== 'user') return;
      setEditError('');
      setEditingMessageId(msg.id);
    },
    [isSending]
  );

  const handleCancelEdit = useCallback(() => {
    if (editSubmitLockRef.current) return;
    setEditingMessageId(null);
    setEditError('');
  }, []);

  const handleSaveEdit = useCallback(
    async (messageId, newContent) => {
      const convId = activeConvIdRef.current;
      const trimmed = (newContent || '').trim();
      if (!convId || !messageId) return;
      if (!trimmed) {
        setEditError('Message cannot be empty.');
        return;
      }
      if (isSending || editSubmitLockRef.current) return;

      const startSeq = loadSeqRef.current;
      editSubmitLockRef.current = true;
      setIsEditSubmitting(true);
      setIsSending(true);
      setEditError('');
      setError('');
      setStatusLabel('Generating updated response...');

      const controller = new AbortController();
      abortRef.current = controller;

      const originalMsg = messages.find((m) => m.id === messageId);
      const hasMediaUpload = (originalMsg?.attachments || []).some(
        (a) =>
          (a?.mime_type || '').startsWith('image/') ||
          (a?.mime_type || '').startsWith('audio/') ||
          (a?.mime_type || '').startsWith('video/')
      );
      const hasWorkspaceAtt = Boolean(conversationWorkspaceRef.current);
      const shouldTryStream =
        streamEnabled &&
        !hasWorkspaceAtt &&
        !hasMediaUpload &&
        typeof api.streamEditMessage === 'function';

      let resp = null;
      let activeStreamMsgId = null;
      let streamStarted = false;
      let streamFailedGracefully = false;

      try {
        if (shouldTryStream) {
          setIsStreaming(true);
          try {
            const streamResult = await api.streamEditMessage(
              convId,
              messageId,
              { content: trimmed, mode: 'auto' },
              {
                signal: controller.signal,
                onEvent: (eventName, data) => {
                  if (loadSeqRef.current !== startSeq || activeConvIdRef.current !== convId) {
                    return;
                  }
                  if (eventName === 'start' && data?.mode === 'stream' && data?.message_id) {
                    streamStarted = true;
                    activeStreamMsgId = data.message_id;
                    setEditingMessageId(null);
                    setEditError('');
                    scrollModeRef.current = 'smooth';
                    const baseMsgs = Array.isArray(data.messages) ? data.messages : [];
                    setMessages([
                      ...baseMsgs.filter((m) => m.id !== activeStreamMsgId),
                      {
                        id: activeStreamMsgId,
                        role: 'assistant',
                        content: '',
                        artifacts: [],
                        status: 'streaming',
                      },
                    ]);
                  } else if (eventName === 'chunk' && data?.delta && data?.message_id) {
                    setStatusLabel('Streaming updated response...');
                    scrollModeRef.current = 'smooth';
                    setMessages((prev) =>
                      prev.map((m) =>
                        m.id === data.message_id
                          ? { ...m, content: `${m.content || ''}${data.delta}` }
                          : m
                      )
                    );
                  } else if (eventName === 'error') {
                    streamFailedGracefully = true;
                    const errText =
                      data?.error || 'Unable to regenerate response. Please try again.';
                    if (data?.rolled_back) {
                      if (Array.isArray(data.messages)) {
                        setMessages(data.messages);
                      }
                      setEditingMessageId(messageId);
                      setEditError(errText);
                    } else if (data?.assistant_message) {
                      setMessages((prev) =>
                        prev.map((m) =>
                          m.id === data.assistant_message.id ? data.assistant_message : m
                        )
                      );
                    } else if (activeStreamMsgId) {
                      setMessages((prev) =>
                        prev.map((m) =>
                          m.id === activeStreamMsgId
                            ? { ...m, status: 'failed', error_message: errText }
                            : m
                        )
                      );
                    } else {
                      setEditError(errText);
                    }
                  }
                },
              }
            );
            if (streamResult?.done) {
              resp = streamResult.done;
            }
          } catch (streamErr) {
            if (streamErr?.name === 'AbortError') throw streamErr;
            if (streamErr?.canFallback && !streamStarted) {
              setIsStreaming(false);
              resp = await api.editMessage(
                convId,
                messageId,
                { content: trimmed, mode: 'auto' },
                controller.signal
              );
            } else {
              throw streamErr;
            }
          } finally {
            setIsStreaming(false);
          }
        } else {
          resp = await api.editMessage(
            convId,
            messageId,
            { content: trimmed, mode: 'auto' },
            controller.signal
          );
        }

        if (streamFailedGracefully && !resp) {
          return;
        }
        if (!resp) {
          return;
        }

        if (resp.conversation) {
          setConversations((prev) =>
            prev.map((c) => (c.id === resp.conversation.id ? resp.conversation : c))
          );
        }
        if (loadSeqRef.current === startSeq && activeConvIdRef.current === convId) {
          setEditingMessageId(null);
          setEditError('');
          setActiveTaskId(resp.task_id || null);
          if (resp.model_status) {
            setModelStatus(resp.model_status);
          }
          scrollModeRef.current = 'smooth';
          if (Array.isArray(resp.messages)) {
            setMessages(resp.messages);
          }
        }
      } catch (err) {
        if (err?.name === 'AbortError') {
          if (streamStarted && activeConvIdRef.current === convId) {
            api
              .getConversation(convId)
              .then((detail) => {
                if (loadSeqRef.current === startSeq && activeConvIdRef.current === convId) {
                  setMessages(detail.messages || []);
                }
              })
              .catch(() => {});
          }
        } else if (loadSeqRef.current === startSeq && activeConvIdRef.current === convId) {
          const msg =
            err?.message || 'Could not regenerate response. Your original message was preserved.';
          if (!streamStarted) {
            setEditError(msg);
          } else {
            setError(msg);
          }
        }
      } finally {
        editSubmitLockRef.current = false;
        setIsEditSubmitting(false);
        setIsSending(false);
        setIsStreaming(false);
        setStatusLabel('');
        setActiveTaskId(null);
        abortRef.current = null;
      }
    },
    [isSending, streamEnabled, messages]
  );

  const handleSwitchMessageVersion = useCallback(
    async (targetVersionId) => {
      const convId = activeConvIdRef.current;
      if (!convId || !targetVersionId || isSending || editSubmitLockRef.current) return;
      const startSeq = loadSeqRef.current;
      setError('');
      setEditingMessageId(null);
      setEditError('');
      try {
        const detail = await api.activateMessageVersion(convId, targetVersionId);
        if (loadSeqRef.current === startSeq && activeConvIdRef.current === convId) {
          scrollModeRef.current = 'none';
          setMessages(detail.messages || []);
          api
            .conversationStatus(convId)
            .then((st) => {
              if (loadSeqRef.current === startSeq && activeConvIdRef.current === convId && st) {
                setModelStatus(st);
              }
            })
            .catch(() => {});
        }
      } catch (err) {
        if (loadSeqRef.current === startSeq && activeConvIdRef.current === convId) {
          setError(err?.message || 'Could not switch message version.');
        }
      }
    },
    [isSending]
  );

  const handleRegenerate = useCallback(
    (assistantMsg) => {
      if (isSending) return;
      const idx = messages.findIndex((m) => m.id === assistantMsg.id);
      if (idx <= 0) return;
      for (let i = idx - 1; i >= 0; i--) {
        if (messages[i].role === 'user' && messages[i].content) {
          executeSend(messages[i].content, [], 'auto');
          return;
        }
      }
    },
    [isSending, messages, executeSend]
  );

  const upsertExecutionArtifact = useCallback((messageId, targetExecId, updater) => {
    scrollModeRef.current = 'none';
    setMessages((prev) =>
      prev.map((m) => {
        if (m.id !== messageId) return m;
        const prevArts = Array.isArray(m.artifacts) ? m.artifacts : [];
        let found = false;
        const nextArts = prevArts.map((a) => {
          if (a?.type === 'code_execution' && a.execution_id === targetExecId) {
            found = true;
            return updater(a);
          }
          return a;
        });
        if (!found) {
          const created = updater(null);
          return created ? { ...m, artifacts: [...prevArts, created] } : m;
        }
        return { ...m, artifacts: nextArts };
      })
    );
  }, []);

  const executeCodeStream = useCallback(
    async ({ payload, messageId, replaceExecutionId, syncNarrative = false }) => {
      setError('');
      let currentExecId = replaceExecutionId || null;
      let liveStarted = false;

      const fallbackBatch = async () => {
        const result = await api.runCode(payload);
        const matchId = replaceExecutionId || result.execution_id;
        scrollModeRef.current = 'none';
        setMessages((prev) =>
          prev.map((m) => {
            if (m.id !== messageId) return m;
            const prevArts = Array.isArray(m.artifacts) ? m.artifacts : [];
            let replaced = false;
            const nextArts = prevArts.map((a) => {
              if (a?.type === 'code_execution' && a.execution_id === matchId) {
                replaced = true;
                return { ...result, pending_input_request: null };
              }
              return a;
            });
            return {
              ...m,
              content:
                syncNarrative && typeof result.message_content === 'string' && result.message_content
                  ? result.message_content
                  : m.content,
              artifacts: replaced ? nextArts : [...prevArts, { ...result, pending_input_request: null }],
            };
          })
        );
      };

      try {
        if (typeof api.streamRunCode !== 'function') {
          await fallbackBatch();
          return;
        }
        await api.streamRunCode(payload, {
          onEvent: (eventName, data) => {
            if (eventName === 'start' && data?.execution_id) {
              liveStarted = true;
              const matchTarget = currentExecId || data.execution_id;
              const nextExecId = data.execution_id;
              upsertExecutionArtifact(messageId, matchTarget, (existing) => ({
                ...(existing || {}),
                type: 'code_execution',
                execution_id: nextExecId,
                conversation_id: payload.conversation_id,
                message_id: messageId,
                language: data.language || payload.language || existing?.language || 'python',
                language_label: data.language_label || existing?.language_label || 'Python',
                runtime_version: data.runtime_version || existing?.runtime_version || null,
                files:
                  data.files ||
                  existing?.files ||
                  payload.files ||
                  (payload.code
                    ? [{
                        name:
                          data.entry_file ||
                          payload.entry_file ||
                          ({
                            python: 'main.py', javascript: 'main.js', js: 'main.js', node: 'main.js',
                            typescript: 'main.ts', ts: 'main.ts', java: 'Main.java',
                            c: 'main.c', cpp: 'main.cpp', 'c++': 'main.cpp', go: 'main.go',
                            rust: 'main.rs', php: 'main.php', ruby: 'main.rb', bash: 'main.sh',
                            sh: 'main.sh', sql: 'query.sql', kotlin: 'Main.kt', csharp: 'Program.cs',
                          }[String(data.language || payload.language || '').toLowerCase()] || 'main.txt'),
                        content: payload.code,
                      }]
                    : []),
                entry_file: data.entry_file || existing?.entry_file || payload.entry_file || 'main.txt',
                status: 'running',
                compile_status: 'not_applicable',
                stdout: '',
                stderr: '',
                exit_code: null,
                duration_ms: 0,
                isolated: Boolean(data.isolated ?? true),
                pending_input_request: null,
                error_message: null,
              }));
              currentExecId = nextExecId;
            } else if (eventName === 'stdout' && data?.delta && (data?.execution_id || currentExecId)) {
              const targetId = data.execution_id || currentExecId;
              upsertExecutionArtifact(messageId, targetId, (existing) =>
                existing ? { ...existing, stdout: `${existing.stdout || ''}${data.delta}` } : null
              );
            } else if (eventName === 'stderr' && data?.delta && (data?.execution_id || currentExecId)) {
              const targetId = data.execution_id || currentExecId;
              upsertExecutionArtifact(messageId, targetId, (existing) =>
                existing ? { ...existing, stderr: `${existing.stderr || ''}${data.delta}` } : null
              );
            } else if (eventName === 'input_request' && (data?.execution_id || currentExecId)) {
              const targetId = data.execution_id || currentExecId;
              upsertExecutionArtifact(messageId, targetId, (existing) =>
                existing
                  ? {
                      ...existing,
                      status: 'awaiting_input',
                      badge_label: 'Input Required',
                      tone: 'info',
                      pending_input_request: {
                        prompt: data.prompt || '',
                        input_seq: data.input_seq || 1,
                      },
                    }
                  : null
              );
            } else if (eventName === 'done' && data) {
              const targetId = currentExecId || data.execution_id;
              scrollModeRef.current = 'none';
              setMessages((prev) =>
                prev.map((m) => {
                  if (m.id !== messageId) return m;
                  const prevArts = Array.isArray(m.artifacts) ? m.artifacts : [];
                  let replaced = false;
                  const nextArts = prevArts.map((a) => {
                    if (
                      a?.type === 'code_execution' &&
                      (a.execution_id === targetId || a.execution_id === data.execution_id || (replaceExecutionId && a.execution_id === replaceExecutionId))
                    ) {
                      replaced = true;
                      return { ...data, pending_input_request: null };
                    }
                    return a;
                  });
                  return {
                    ...m,
                    content:
                      syncNarrative && typeof data.message_content === 'string' && data.message_content
                        ? data.message_content
                        : m.content,
                    artifacts: replaced ? nextArts : [...prevArts, { ...data, pending_input_request: null }],
                  };
                })
              );
            } else if (eventName === 'error') {
              setError(data?.error || 'Could not execute code.');
            }
          },
        });
      } catch (err) {
        if (err?.canFallback && !liveStarted) {
          await fallbackBatch();
        } else {
          setError(err?.message || 'Could not execute code.');
        }
      }
    },
    [upsertExecutionArtifact]
  );

  const handleRunCode = useCallback(
    async ({ language, code, messageId, conversationId, replaceExecutionId }) => {
      await executeCodeStream({
        payload: {
          language,
          code,
          conversation_id: conversationId || activeConvIdRef.current,
          message_id: messageId,
          replace_execution_id: replaceExecutionId || undefined,
          defer_if_stdin_required: false,
        },
        messageId,
        replaceExecutionId,
        syncNarrative: false,
      });
    },
    [executeCodeStream]
  );

  const handleRerunCode = useCallback(
    async ({ artifact, messageId, conversationId, cliArgs, stdinData }) => {
      await executeCodeStream({
        payload: {
          language: artifact.language,
          files: artifact.files,
          entry_file: artifact.entry_file || undefined,
          cli_args: Array.isArray(cliArgs) && cliArgs.length > 0 ? cliArgs : undefined,
          stdin_data: typeof stdinData === 'string' && stdinData.length > 0 ? stdinData : undefined,
          conversation_id: conversationId || activeConvIdRef.current,
          message_id: messageId,
          replace_execution_id: artifact.execution_id,
          defer_if_stdin_required: false,
        },
        messageId,
        replaceExecutionId: artifact.execution_id,
        syncNarrative: true,
      });
    },
    [executeCodeStream]
  );

  const handleSubmitCodeStdin = useCallback(
    async ({ executionId, input, messageId }) => {
      await api.sendCodeStdin(executionId, input);
      upsertExecutionArtifact(messageId, executionId, (existing) =>
        existing
          ? {
              ...existing,
              status: 'running',
              badge_label: null,
              tone: null,
              pending_input_request: null,
            }
          : null
      );
    },
    [upsertExecutionArtifact]
  );

  const handleCancelCodeExecution = useCallback(async ({ executionId }) => {
    try {
      await api.cancelCodeExecution(executionId);
    } catch (err) {
      setError(err?.message || 'Could not stop execution.');
    }
  }, []);

  const handleSendClick = async () => {
    const text = prompt;
    const files = attachments;
    const trimmed = (text || '').trim();
    if (!trimmed || isSending) return;
    setPrompt('');
    setAttachments([]);

    const hasWorkspace = Boolean(attachedWorkspaceRef.current || conversationWorkspaceRef.current);
    const hasMedia = files.some((f) =>
      (f.mime_type || '').startsWith('image/') ||
      (f.mime_type || '').startsWith('audio/') ||
      (f.mime_type || '').startsWith('video/')
    );
    const isImgOrDoc =
      /\b(generate|create|make|render|draw|paint|sketch|illustrate)\b.{0,45}\b(image|picture|photo|illustration|artwork|drawing|painting|logo|poster|wallpaper)\b/i.test(trimmed) ||
      /\b(generate|create|make|export|convert|save|produce|build|prepare|package|bundle)\b.{0,65}\b(pdf|docx|word\s+doc|pptx|powerpoint|presentation|slides?|xlsx|excel|spreadsheet|csv|markdown|txt|text\s+file|zip|archive)\b/i.test(trimmed);

    if (!hasWorkspace && !hasMedia && !isImgOrDoc && typeof api.previewBlueprint === 'function') {
      try {
        const preview = await api.previewBlueprint(trimmed);
        if (preview?.is_project_goal) {
          setBlueprintDraft({ text, files, mode: 'auto', blueprint: preview });
          return;
        }
      } catch {
        // Fall through cleanly to normal send if preview endpoint is unavailable
      }
    }
    executeSend(text, files, 'auto');
  };

  const handleBlueprintCancel = () => {
    if (blueprintDraft) {
      setPrompt(blueprintDraft.text);
      setAttachments(blueprintDraft.files || []);
    }
    setBlueprintDraft(null);
  };

  const handleBlueprintApprove = (finalPrompt, meta = {}) => {
    const draft = blueprintDraft;
    setBlueprintDraft(null);
    if (!draft) return;
    executeSend(finalPrompt, draft.files || [], draft.mode || 'auto', false, null, {
      allowNetwork: Boolean(meta?.full_runtime_verify),
    });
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
            onClick={() => {
              setStreamEnabled((prev) => {
                const next = !prev;
                try {
                  localStorage.setItem('ascen_chat_streaming', String(next));
                } catch {
                  // ignore storage errors
                }
                return next;
              });
            }}
            title={streamEnabled ? 'Progressive streaming enabled (click to switch to standard mode)' : 'Standard mode (click to enable streaming)'}
            className={`hidden sm:inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] font-medium transition-colors ${
              streamEnabled
                ? 'border-emerald-200 dark:border-emerald-800/60 bg-emerald-50 dark:bg-emerald-950/30 text-emerald-700 dark:text-emerald-300'
                : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-500 dark:text-slate-400'
            }`}
          >
            <span className={`h-1.5 w-1.5 rounded-full ${streamEnabled ? 'bg-emerald-500' : 'bg-slate-400'}`} />
            {streamEnabled ? 'Stream' : 'Standard'}
          </button>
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
        <div
          ref={messagesContainerRef}
          className="flex-1 overflow-y-auto px-4 py-6 sm:px-8"
        >
          <div className="mx-auto max-w-3xl space-y-5">
            {loadingMessages ? (
              <div className="flex items-center justify-center py-20">
                <Loader2 className="h-5 w-5 animate-spin text-violet-500" />
              </div>
            ) : messages.length === 0 && !isSending ? (
              <div className="py-16 text-center space-y-2">
                <h2 className="text-xl font-semibold text-slate-800 dark:text-slate-100">
                  How can I help you today?
                </h2>
                <p className="text-sm text-slate-500 dark:text-slate-400">
                  Ask a question, upload files to analyze, or request a step-by-step plan.
                </p>
              </div>
            ) : null}

            {messages.map((msg) => (
              <MessageBubble
                key={msg.id}
                message={msg}
                conversationId={activeConvId}
                onRegenerate={msg.role === 'assistant' ? handleRegenerate : undefined}
                disableRegenerate={isSending}
                onRunCode={handleRunCode}
                onRerunCode={handleRerunCode}
                onSubmitStdin={handleSubmitCodeStdin}
                onCancelExecution={handleCancelCodeExecution}
                isEditing={editingMessageId === msg.id}
                onStartEdit={msg.role === 'user' ? handleStartEdit : undefined}
                onCancelEdit={handleCancelEdit}
                onSaveEdit={handleSaveEdit}
                editError={editingMessageId === msg.id ? editError : ''}
                editSubmitting={editingMessageId === msg.id && isEditSubmitting}
                disableEdit={isSending}
                onSwitchVersion={msg.role === 'user' ? handleSwitchMessageVersion : undefined}
                onOpenWorkspace={onOpenWorkspace}
                onQuickReply={(optionText) => executeSend(optionText, [], 'auto')}
              />
            ))}

            {isSending && (
              liveAgentTrace ? (
                <div className="max-w-xl">
                  <AgentActivityTimeline trace={liveAgentTrace} live />
                </div>
              ) : statusLabel?.toLowerCase().includes('document') ? (
                <GenerationProgress
                  label={statusLabel}
                  detail="Structuring content and formatting your downloadable file..."
                />
              ) : (
                <div className="flex items-center gap-2.5 rounded-2xl bg-sky-50/70 dark:bg-slate-900 border border-sky-200/60 dark:border-slate-800 px-4 py-3 text-xs font-medium text-blue-700 dark:text-violet-300 w-fit">
                  {isStreaming ? (
                    <span className="h-2.5 w-2.5 rounded-full bg-emerald-500 animate-pulse" />
                  ) : (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  )}
                  <span>{statusLabel || (isStreaming ? 'Streaming response...' : 'Working on your request...')}</span>
                </div>
              )
            )}

            {error && (
              <div className="rounded-2xl border border-rose-200 dark:border-rose-800/60 bg-rose-50 dark:bg-rose-950/30 px-4 py-3 text-xs text-rose-700 dark:text-rose-300">
                {error}
              </div>
            )}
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

      <BlueprintPreviewModal
        open={Boolean(blueprintDraft)}
        promptText={blueprintDraft?.text || ''}
        blueprint={blueprintDraft?.blueprint || null}
        onCancel={handleBlueprintCancel}
        onApprove={handleBlueprintApprove}
      />
    </div>
  );
}
