import { useEffect, useRef, useState } from 'react';
import {
  Check,
  Clock,
  FileDiff,
  Loader2,
  MessageSquare,
  MessageSquarePlus,
  Pencil,
  Search,
  Trash2,
  X,
} from 'lucide-react';

function formatRelativeTime(iso) {
  if (!iso) return '';
  const ts = new Date(iso).getTime();
  if (!Number.isFinite(ts)) return '';
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diffSec < 60) return 'Just now';
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  const diffDay = Math.floor(diffHr / 24);
  if (diffDay < 7) return `${diffDay}d ago`;
  return new Date(ts).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

export default function WorkspaceChatHistorySidebar({
  chats = [],
  activeChatId = null,
  loading = false,
  busy = false,
  searchQuery = '',
  onSearchChange,
  onNewChat,
  onSelectChat,
  onRenameChat,
  onDeleteChat,
}) {
  const [editingId, setEditingId] = useState(null);
  const [draftTitle, setDraftTitle] = useState('');
  const [confirmDeleteId, setConfirmDeleteId] = useState(null);
  const editInputRef = useRef(null);

  useEffect(() => {
    if (editingId && editInputRef.current) {
      editInputRef.current.focus();
      editInputRef.current.select();
    }
  }, [editingId]);

  const startRename = (chat, e) => {
    e?.stopPropagation();
    setConfirmDeleteId(null);
    setEditingId(chat.id);
    setDraftTitle(chat.title || 'New Chat');
  };

  const commitRename = async (chatId) => {
    const trimmed = draftTitle.trim();
    setEditingId(null);
    if (!trimmed) return;
    await onRenameChat?.(chatId, trimmed);
  };

  const cancelRename = () => {
    setEditingId(null);
    setDraftTitle('');
  };

  return (
    <div className="flex h-full flex-col overflow-hidden bg-slate-50/60 dark:bg-slate-950">
      {/* Header + New Chat */}
      <div className="flex items-center justify-between gap-2 border-b border-slate-200 dark:border-slate-800 px-3 py-2.5 shrink-0">
        <div className="flex items-center gap-1.5 min-w-0">
          <MessageSquare className="h-3.5 w-3.5 text-violet-600 dark:text-violet-400 shrink-0" />
          <span className="text-xs font-semibold text-slate-800 dark:text-slate-100 truncate">
            Chat History
          </span>
          <span className="rounded bg-slate-200/80 dark:bg-slate-800 px-1.5 py-0.5 text-[10px] font-mono text-slate-600 dark:text-slate-400">
            {chats.length}
          </span>
        </div>
        <button
          type="button"
          disabled={busy}
          onClick={() => onNewChat?.()}
          title="Start a new AI Agent chat"
          className="inline-flex items-center gap-1 rounded-lg ascen-gradient px-2.5 py-1 text-[11px] font-semibold text-white shadow-xs hover:opacity-95 disabled:opacity-50 shrink-0"
        >
          {busy ? (
            <Loader2 className="h-3 w-3 animate-spin" />
          ) : (
            <MessageSquarePlus className="h-3 w-3" />
          )}
          New Chat
        </button>
      </div>

      {/* Search */}
      <div className="border-b border-slate-200 dark:border-slate-800 p-2 shrink-0">
        <div className="relative flex items-center">
          <Search className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-slate-400" />
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => onSearchChange?.(e.target.value)}
            placeholder="Search conversations…"
            aria-label="Search conversations"
            className="w-full rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 pl-8 pr-7 py-1.5 text-xs text-slate-800 dark:text-slate-100 placeholder:text-slate-400 focus:border-violet-500 focus:outline-none"
          />
          {searchQuery && (
            <button
              type="button"
              onClick={() => onSearchChange?.('')}
              aria-label="Clear search"
              className="absolute right-2 rounded p-0.5 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200"
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </div>
      </div>

      {/* Conversation List */}
      <div className="flex-1 overflow-y-auto p-2 space-y-1">
        {loading && chats.length === 0 ? (
          <div className="flex items-center justify-center py-8 text-xs text-slate-400">
            <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
            Loading chats…
          </div>
        ) : chats.length === 0 ? (
          <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 p-4 text-center text-xs text-slate-500 dark:text-slate-400">
            {searchQuery
              ? 'No conversations match your search.'
              : 'No previous conversations yet.'}
          </div>
        ) : (
          chats.map((chat) => {
            const isActive = chat.id === activeChatId;
            const isEditing = editingId === chat.id;
            const isConfirmingDelete = confirmDeleteId === chat.id;

            return (
              <div
                key={chat.id}
                onClick={() => {
                  if (!isEditing && !isConfirmingDelete && !busy) {
                    onSelectChat?.(chat.id);
                  }
                }}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if ((e.key === 'Enter' || e.key === ' ') && !isEditing && !isConfirmingDelete && !busy) {
                    e.preventDefault();
                    onSelectChat?.(chat.id);
                  }
                }}
                aria-current={isActive ? 'true' : undefined}
                className={`group rounded-xl border px-2.5 py-2 text-left transition-colors cursor-pointer ${
                  isActive
                    ? 'border-violet-300 bg-violet-50/90 text-violet-950 dark:border-violet-700/70 dark:bg-violet-950/40 dark:text-violet-100 shadow-2xs'
                    : 'border-transparent hover:border-slate-200 hover:bg-white dark:hover:border-slate-800 dark:hover:bg-slate-900/70 text-slate-700 dark:text-slate-300'
                }`}
              >
                {isEditing ? (
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      e.stopPropagation();
                      commitRename(chat.id);
                    }}
                    onClick={(e) => e.stopPropagation()}
                    className="flex items-center gap-1"
                  >
                    <input
                      ref={editInputRef}
                      type="text"
                      value={draftTitle}
                      onChange={(e) => setDraftTitle(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Escape') {
                          e.stopPropagation();
                          cancelRename();
                        }
                      }}
                      aria-label="Rename conversation"
                      className="min-w-0 flex-1 rounded border border-violet-400 bg-white dark:bg-slate-900 px-1.5 py-0.5 text-xs text-slate-900 dark:text-slate-100 focus:outline-none"
                    />
                    <button
                      type="submit"
                      aria-label="Save title"
                      className="rounded p-1 text-emerald-600 hover:bg-emerald-100 dark:text-emerald-400 dark:hover:bg-emerald-950/60"
                    >
                      <Check className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={cancelRename}
                      aria-label="Cancel rename"
                      className="rounded p-1 text-slate-400 hover:bg-slate-200 dark:hover:bg-slate-800"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </form>
                ) : isConfirmingDelete ? (
                  <div
                    onClick={(e) => e.stopPropagation()}
                    className="space-y-1.5"
                  >
                    <p className="text-[11px] font-medium text-rose-700 dark:text-rose-300">
                      Delete &ldquo;{chat.title}&rdquo;?
                    </p>
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => {
                          setConfirmDeleteId(null);
                          onDeleteChat?.(chat.id);
                        }}
                        className="rounded bg-rose-600 px-2 py-0.5 text-[10px] font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
                      >
                        Delete
                      </button>
                      <button
                        type="button"
                        onClick={() => setConfirmDeleteId(null)}
                        className="rounded border border-slate-300 dark:border-slate-700 px-2 py-0.5 text-[10px] font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800"
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                ) : (
                  <div className="flex items-start justify-between gap-1.5">
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate text-xs font-medium">
                          {chat.title || 'New Chat'}
                        </span>
                        {chat.has_staged_changes && (
                          <span
                            title="Has pending staged changes"
                            className="inline-flex items-center gap-0.5 rounded bg-amber-100 dark:bg-amber-950/60 px-1 py-0.2 text-[9px] font-semibold text-amber-700 dark:text-amber-300 shrink-0"
                          >
                            <FileDiff className="h-2.5 w-2.5" />
                            staged
                          </span>
                        )}
                      </div>
                      <div className="flex items-center gap-2 text-[10px] text-slate-500 dark:text-slate-400">
                        <span className="inline-flex items-center gap-1">
                          <Clock className="h-2.5 w-2.5" />
                          {formatRelativeTime(chat.updated_at)}
                        </span>
                        <span>·</span>
                        <span>{chat.message_count || 0} msg</span>
                      </div>
                    </div>
                    <div
                      onClick={(e) => e.stopPropagation()}
                      className={`flex items-center gap-0.5 shrink-0 transition-opacity ${
                        isActive ? 'opacity-100' : 'opacity-0 group-hover:opacity-100 focus-within:opacity-100'
                      }`}
                    >
                      <button
                        type="button"
                        disabled={busy}
                        onClick={(e) => startRename(chat, e)}
                        title="Rename conversation"
                        aria-label={`Rename ${chat.title}`}
                        className="rounded p-1 text-slate-400 hover:bg-slate-200 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200 disabled:opacity-50"
                      >
                        <Pencil className="h-3 w-3" />
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={(e) => {
                          e.stopPropagation();
                          setEditingId(null);
                          setConfirmDeleteId(chat.id);
                        }}
                        title="Delete conversation"
                        aria-label={`Delete ${chat.title}`}
                        className="rounded p-1 text-slate-400 hover:bg-rose-100 hover:text-rose-600 dark:hover:bg-rose-950/60 dark:hover:text-rose-400 disabled:opacity-50"
                      >
                        <Trash2 className="h-3 w-3" />
                      </button>
                    </div>
                  </div>
                )}
              </div>
            );
          })
        )}
      </div>
    </div>
  );
}
