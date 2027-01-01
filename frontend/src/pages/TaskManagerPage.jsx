import { useCallback, useEffect, useRef, useState } from 'react';
import {
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Code2,
  Download,
  ExternalLink,
  Loader2,
  Play,
  Plus,
  ShieldCheck,
  Sparkles,
  Square,
  Trash2,
  XCircle,
} from 'lucide-react';
import { api, buildFileUrl } from '../services/api';
import { applyLiveTaskEvent, mergeTaskDetail } from '../utils/taskStateUtils';

const STATUS_BADGE = {
  pending: {
    label: 'Pending',
    icon: Clock,
    cls: 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300',
  },
  running: {
    label: 'Running',
    icon: Loader2,
    cls: 'bg-sky-100 text-blue-700 dark:bg-sky-950/60 dark:text-sky-300',
    spin: true,
  },
  completed: {
    label: 'Completed',
    icon: CheckCircle2,
    cls: 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300',
  },
  completed_unverified: {
    label: 'Unverified',
    icon: Clock,
    cls: 'bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300',
  },
  needs_review: {
    label: 'Needs Review',
    icon: XCircle,
    cls: 'bg-orange-100 text-orange-800 dark:bg-orange-950/60 dark:text-orange-300',
  },
  failed: {
    label: 'Failed',
    icon: XCircle,
    cls: 'bg-rose-100 text-rose-700 dark:bg-rose-950/50 dark:text-rose-300',
  },
  cancelled: {
    label: 'Cancelled',
    icon: Square,
    cls: 'bg-amber-100 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300',
  },
};

export default function TaskManagerPage({ liveTaskEvent, onOpenWorkspace = null }) {
  const [tasks, setTasks] = useState([]);
  const [loading, setLoading] = useState(true);
  const [expandedId, setExpandedId] = useState(null);
  const [detailMap, setDetailMap] = useState({});
  const [showCreate, setShowCreate] = useState(false);
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [priority, setPriority] = useState(2);
  const [requiresApproval, setRequiresApproval] = useState(false);
  const [goalText, setGoalText] = useState('');
  const [runningGoal, setRunningGoal] = useState(false);
  const [goalResult, setGoalResult] = useState(null);
  const [showGoalPreview, setShowGoalPreview] = useState(false);
  const [sandboxInfo, setSandboxInfo] = useState(null);
  const [recoveringIds, setRecoveringIds] = useState({});
  const [openingWorkspaceFileId, setOpeningWorkspaceFileId] = useState(null);
  const [workspaceHandoffFeedback, setWorkspaceHandoffFeedback] = useState(null);
  const [error, setError] = useState('');
  const openingWorkspaceRef = useRef(false);
  const expandedIdRef = useRef(null);
  const tasksRef = useRef([]);
  const detailMapRef = useRef({});

  useEffect(() => {
    expandedIdRef.current = expandedId;
  }, [expandedId]);

  useEffect(() => {
    tasksRef.current = tasks;
  }, [tasks]);

  useEffect(() => {
    detailMapRef.current = detailMap;
  }, [detailMap]);

  const refreshTaskDetail = useCallback(async (taskId) => {
    if (!taskId) return;
    try {
      const detail = await api.getTask(taskId);
      setDetailMap((prev) => mergeTaskDetail(prev, detail));
    } catch {
      // Keep existing rendered detail on transient fetch errors; do not break live WS updates
    }
  }, []);

  const loadTasks = useCallback(async () => {
    setLoading(true);
    try {
      const [data, sbx] = await Promise.all([
        api.listTasks(),
        api.sandboxStatus().catch(() => null),
      ]);
      setTasks(data);
      setSandboxInfo(sbx);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadTasks();
  }, [loadTasks]);

  // Apply live WebSocket updates immediately for both parent tasks and subtasks
  useEffect(() => {
    if (!liveTaskEvent?.data) return;
    const {
      nextTasks,
      nextDetailMap,
      refreshDetailTaskId,
      clearRecoveryTaskId,
      recoveryParentTaskId,
    } = applyLiveTaskEvent(tasksRef.current, detailMapRef.current, liveTaskEvent);

    if (recoveryParentTaskId) {
      setRecoveringIds((prev) => ({ ...prev, [recoveryParentTaskId]: true }));
      return;
    }
    if (clearRecoveryTaskId) {
      setRecoveringIds((prev) => {
        if (!prev[clearRecoveryTaskId]) return prev;
        const next = { ...prev };
        delete next[clearRecoveryTaskId];
        return next;
      });
    }
    if (nextTasks !== tasksRef.current) {
      tasksRef.current = nextTasks;
      setTasks(nextTasks);
    }
    if (nextDetailMap !== detailMapRef.current) {
      detailMapRef.current = nextDetailMap;
      setDetailMap(nextDetailMap);
    }
    if (refreshDetailTaskId && expandedIdRef.current === refreshDetailTaskId) {
      refreshTaskDetail(refreshDetailTaskId);
    }
  }, [liveTaskEvent, refreshTaskDetail]);

  const toggleExpand = async (id) => {
    if (expandedId === id) {
      setExpandedId(null);
      return;
    }
    setExpandedId(id);
    try {
      const detail = await api.getTask(id);
      setDetailMap((prev) => mergeTaskDetail(prev, detail));
    } catch (err) {
      setError(err.message);
    }
  };

  const handleCreate = async (e) => {
    e.preventDefault();
    if (!title.trim()) return;
    setError('');
    try {
      const created = await api.createTask({
        title: title.trim(),
        description: description.trim(),
        priority: Number(priority),
        requires_approval: requiresApproval,
      });
      setTasks((prev) => [created, ...prev]);
      setTitle('');
      setDescription('');
      setRequiresApproval(false);
      setShowCreate(false);
    } catch (err) {
      setError(err.message);
    }
  };

  const handleRun = async (id) => {
    setError('');
    try {
      const updated = await api.runTask(id);
      setTasks((prev) => prev.map((t) => (t.id === id ? updated : t)));
    } catch (err) {
      setError(err.message);
    }
  };

  const handleApprove = async (id) => {
    setError('');
    try {
      const updated = await api.approveTask(id);
      setTasks((prev) => prev.map((t) => (t.id === id ? updated : t)));
    } catch (err) {
      setError(err.message);
    }
  };

  const handleCancel = async (id) => {
    setError('');
    try {
      const updated = await api.cancelTask(id);
      setTasks((prev) => prev.map((t) => (t.id === id ? updated : t)));
    } catch (err) {
      setError(err.message);
    }
  };

  const handleRunGoal = async (e) => {
    e.preventDefault();
    if (!goalText.trim() || runningGoal) return;
    setError('');
    setRunningGoal(true);
    setGoalResult(null);
    setShowGoalPreview(false);
    try {
      const res = await api.runGoal({ goal: goalText.trim(), generate_assets: true });
      setGoalResult(res);
      setGoalText('');
      await loadTasks();
      if (expandedIdRef.current) {
        await refreshTaskDetail(expandedIdRef.current);
      }
    } catch (err) {
      setError(err.message || 'Could not complete autonomous goal.');
    } finally {
      setRunningGoal(false);
    }
  };

  const handleResume = async (task) => {
    setError('');
    try {
      const res =
        task.task_type === 'autonomous_goal'
          ? await api.resumeGoal(task.id)
          : await api.resumeTask(task.id);
      if (task.task_type === 'autonomous_goal') setGoalResult(res);
      await loadTasks();
      if (expandedIdRef.current) {
        await refreshTaskDetail(expandedIdRef.current);
      }
    } catch (err) {
      setError(err.message);
    }
  };

  const handleVerify = async (id) => {
    setError('');
    try {
      await api.verifyGoal(id, { allow_network: false });
      const detail = await api.getTask(id);
      setDetailMap((prev) => mergeTaskDetail(prev, detail));
      await loadTasks();
    } catch (err) {
      setError(err.message);
    }
  };

  const handleOpenInWorkspace = async (fileId, projectName = null) => {
    if (!fileId || openingWorkspaceRef.current) return;
    openingWorkspaceRef.current = true;
    setOpeningWorkspaceFileId(fileId);
    setWorkspaceHandoffFeedback(null);
    setError('');
    try {
      const ws = await api.openWorkspaceFromFile(fileId, projectName || null);
      setWorkspaceHandoffFeedback({
        fileId,
        type: 'ok',
        text: `Opened "${ws.name}" in Code Workspace.`,
      });
      if (onOpenWorkspace && ws?.id) {
        onOpenWorkspace(ws.id);
      }
    } catch (err) {
      const msg = err?.message || 'Could not open generated project in Code Workspace.';
      setWorkspaceHandoffFeedback({ fileId, type: 'err', text: msg });
      setError(msg);
    } finally {
      openingWorkspaceRef.current = false;
      setOpeningWorkspaceFileId(null);
    }
  };

  const handleDelete = async (id) => {
    try {
      await api.deleteTask(id);
      setTasks((prev) => prev.filter((t) => t.id !== id));
    } catch (err) {
      setError(err.message);
    }
  };

  return (
    <div className="h-full overflow-y-auto px-4 py-8 sm:px-8">
      <div className="mx-auto max-w-5xl space-y-6">
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
          <div>
            <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
              Task Manager
            </h1>
            <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
              Track progress, approve sensitive steps, resume checkpoints, or stop running tasks.
            </p>
            {sandboxInfo && (
              <span
                className={`mt-2 inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                  sandboxInfo.available
                    ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300'
                    : 'bg-amber-50 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300'
                }`}
              >
                {sandboxInfo.available
                  ? 'Execution sandbox: Isolated container ready'
                  : 'Execution sandbox: Static-only (Docker unavailable)'}
              </span>
            )}
          </div>
          <button
            type="button"
            onClick={() => setShowCreate((prev) => !prev)}
            className="inline-flex items-center justify-center gap-2 rounded-xl ascen-gradient px-4 py-2.5 text-sm font-semibold text-white shadow-soft"
          >
            <Plus className="h-4 w-4" />
            New Task
          </button>
        </div>

        {error && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 dark:bg-rose-950/30 dark:border-rose-800/60 px-4 py-3 text-xs text-rose-700 dark:text-rose-300">
            {error}
          </div>
        )}

        {/* Autonomous Goal Runner */}
        <form
          onSubmit={handleRunGoal}
          className="rounded-2xl border border-blue-200/80 dark:border-violet-500/30 ascen-gradient-soft p-4 shadow-card space-y-3"
        >
          <div className="flex items-center gap-2 text-xs font-semibold text-blue-700 dark:text-violet-200">
            <Sparkles className="h-4 w-4 text-violet-600 dark:text-violet-300" />
            <span>Run Autonomous Goal</span>
          </div>
          <div className="flex flex-col sm:flex-row gap-2.5">
            <input
              type="text"
              value={goalText}
              onChange={(e) => setGoalText(e.target.value)}
              disabled={runningGoal}
              placeholder="e.g., Build a portfolio website for a product designer"
              className="flex-1 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2.5 text-sm focus:border-blue-400 focus:outline-none disabled:opacity-60"
            />
            <button
              type="submit"
              disabled={!goalText.trim() || runningGoal}
              className="inline-flex items-center justify-center gap-2 rounded-xl ascen-gradient px-4 py-2.5 text-xs font-semibold text-white shadow-soft disabled:opacity-50"
            >
              {runningGoal ? <Loader2 className="h-4 w-4 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
              {runningGoal ? 'Executing...' : 'Plan & Run'}
            </button>
          </div>
          {goalResult && (
            <div className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-3.5 space-y-2.5 text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-semibold text-slate-900 dark:text-white">
                  {goalResult.summary}
                </span>
                {goalResult.html_preview && (
                  <button
                    type="button"
                    onClick={() => setShowGoalPreview((v) => !v)}
                    className="inline-flex items-center gap-1 rounded-lg border border-blue-200 dark:border-violet-700 px-2.5 py-1 text-[11px] font-medium text-blue-600 dark:text-violet-300"
                  >
                    <ExternalLink className="h-3 w-3" />
                    {showGoalPreview ? 'Hide preview' : 'Preview site'}
                  </button>
                )}
              </div>
              {goalResult.files?.length > 0 && (
                <div className="flex flex-wrap items-center gap-2">
                  {goalResult.files.map((f) => {
                    const urlWithToken = buildFileUrl(f.url);
                    const href = `${urlWithToken}${urlWithToken.includes('?') ? '&' : '?'}download=1`;
                    const isZip = f.mime_type === 'application/zip' || (f.name || '').toLowerCase().endsWith('.zip');
                    const canOpen = isZip && ['completed', 'completed_unverified', 'needs_review'].includes(goalResult.status);
                    const isOpening = openingWorkspaceFileId === f.file_id;
                    return (
                    <div key={f.file_id} className="inline-flex flex-wrap items-center gap-1.5">
                      <a
                        href={href}
                        download={f.name}
                        className="inline-flex items-center gap-1.5 rounded-lg bg-sky-50 dark:bg-slate-800 border border-sky-200 dark:border-slate-700 px-2.5 py-1 text-[11px] font-medium text-blue-700 dark:text-sky-300 hover:underline"
                      >
                        <Download className="h-3 w-3" />
                        {f.name} ({f.size_bytes} B)
                      </a>
                      {canOpen && (
                        <button
                          type="button"
                          disabled={Boolean(openingWorkspaceFileId)}
                          onClick={() =>
                            handleOpenInWorkspace(f.file_id, (f.name || '').replace(/\.zip$/i, ''))
                          }
                          className="inline-flex items-center gap-1.5 rounded-lg bg-violet-50 dark:bg-violet-950/50 border border-violet-200 dark:border-violet-700 px-2.5 py-1 text-[11px] font-medium text-violet-700 dark:text-violet-300 hover:bg-violet-100 dark:hover:bg-violet-900/40 disabled:opacity-50"
                        >
                          {isOpening ? (
                            <Loader2 className="h-3 w-3 animate-spin" />
                          ) : (
                            <Code2 className="h-3 w-3" />
                          )}
                          {isOpening ? 'Opening...' : 'Open in Code Workspace'}
                        </button>
                      )}
                    </div>
                    );
                  })}
                </div>
              )}
              {workspaceHandoffFeedback &&
                goalResult.files?.some((f) => f.file_id === workspaceHandoffFeedback.fileId) && (
                  <p
                    className={`text-[11px] font-medium ${
                      workspaceHandoffFeedback.type === 'ok'
                        ? 'text-emerald-700 dark:text-emerald-300'
                        : 'text-rose-600 dark:text-rose-400'
                    }`}
                  >
                    {workspaceHandoffFeedback.text}
                  </p>
                )}
              {goalResult.verification?.checks?.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {goalResult.verification.checks.map((c) => (
                    <span
                      key={c.name}
                      className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                        c.passed
                          ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300'
                          : 'bg-amber-50 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300'
                      }`}
                    >
                      {c.passed ? '✓' : '⚠'} {c.name.replace(/_/g, ' ')}
                    </span>
                  ))}
                </div>
              )}
              {showGoalPreview && goalResult.html_preview && (
                <iframe
                  title="Goal Output Preview"
                  sandbox="allow-scripts"
                  srcDoc={goalResult.html_preview}
                  className="h-72 w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white"
                />
              )}
            </div>
          )}
        </form>

        {showCreate && (
          <form
            onSubmit={handleCreate}
            className="rounded-2xl border border-blue-200/80 dark:border-violet-500/30 bg-white dark:bg-slate-900 p-5 shadow-card space-y-4"
          >
            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">
                Task title
              </label>
              <input
                type="text"
                required
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder="e.g., Draft quarterly project summary"
                className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2.5 text-sm focus:border-blue-400 focus:outline-none"
              />
            </div>
            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">
                Instructions
              </label>
              <textarea
                rows={3}
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                placeholder="Describe what you want done..."
                className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2.5 text-sm focus:border-blue-400 focus:outline-none"
              />
            </div>
            <div className="flex flex-wrap items-center justify-between gap-4">
              <div className="flex items-center gap-4">
                <select
                  value={priority}
                  onChange={(e) => setPriority(e.target.value)}
                  className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs"
                >
                  <option value={1}>High priority</option>
                  <option value={2}>Medium priority</option>
                  <option value={3}>Low priority</option>
                </select>
                <label className="inline-flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={requiresApproval}
                    onChange={(e) => setRequiresApproval(e.target.checked)}
                    className="rounded border-slate-300"
                  />
                  Require approval before running
                </label>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setShowCreate(false)}
                  className="rounded-xl border border-slate-200 dark:border-slate-700 px-4 py-2 text-xs font-medium text-slate-600 dark:text-slate-300"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  className="rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white"
                >
                  Save Task
                </button>
              </div>
            </div>
          </form>
        )}

        {loading ? (
          <div className="py-12 text-center text-sm text-slate-400">Loading tasks...</div>
        ) : tasks.length === 0 ? (
          <div className="rounded-3xl border border-dashed border-slate-300 dark:border-slate-700 p-12 text-center text-sm text-slate-500 dark:text-slate-400">
            No tasks yet. Tasks created from Chat or here will appear with live progress.
          </div>
        ) : (
          <div className="space-y-3">
            {tasks.map((task) => {
              const badge = STATUS_BADGE[task.status] || STATUS_BADGE.pending;
              const BadgeIcon = badge.icon;
              const expanded = expandedId === task.id;
              const detail = detailMap[task.id];

              return (
                <div
                  key={task.id}
                  className="rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-card overflow-hidden"
                >
                  <div className="p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                    <div className="min-w-0 flex-1 space-y-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-medium ${badge.cls}`}>
                          <BadgeIcon className={`h-3 w-3 ${badge.spin ? 'animate-spin' : ''}`} />
                          {badge.label}
                        </span>
                        <h3 className="text-sm font-semibold text-slate-900 dark:text-white truncate">
                          {task.title}
                        </h3>
                        {task.requires_approval && !task.approved && task.status === 'pending' && (
                          <span className="inline-flex items-center gap-1 rounded-full bg-violet-50 dark:bg-violet-950/50 border border-violet-200 dark:border-violet-800 px-2 py-0.5 text-[10px] font-semibold text-violet-700 dark:text-violet-300">
                            Approval required
                          </span>
                        )}
                        {recoveringIds[task.id] && task.status === 'running' && (
                          <span className="inline-flex items-center gap-1 rounded-full bg-amber-50 dark:bg-amber-950/50 border border-amber-200 dark:border-amber-800 px-2 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300">
                            <Loader2 className="h-2.5 w-2.5 animate-spin" />
                            Recovering automatically...
                          </span>
                        )}
                      </div>

                      {/* Progress bar */}
                      <div className="h-1.5 w-full max-w-md overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
                        <div
                          className="h-full ascen-gradient transition-all duration-300"
                          style={{ width: `${['completed', 'completed_unverified'].includes(task.status) ? 100 : (task.progress || 0)}%` }}
                        />
                      </div>

                      {task.error_message && (
                        <p className="text-xs text-rose-600 dark:text-rose-400">
                          {task.error_message}
                        </p>
                      )}
                    </div>

                    <div className="flex items-center gap-1.5 shrink-0">
                      {task.requires_approval && !task.approved && task.status === 'pending' && (
                        <button
                          type="button"
                          onClick={() => handleApprove(task.id)}
                          className="inline-flex items-center gap-1 rounded-xl bg-violet-50 dark:bg-violet-950/50 border border-violet-200 dark:border-violet-700 px-3 py-1.5 text-xs font-medium text-violet-700 dark:text-violet-300"
                        >
                          <ShieldCheck className="h-3.5 w-3.5" />
                          Approve
                        </button>
                      )}
                      {['completed', 'completed_unverified', 'needs_review'].includes(task.status) && task.task_type === 'autonomous_goal' && (
                        <button
                          type="button"
                          onClick={() => handleVerify(task.id)}
                          className="inline-flex items-center gap-1 rounded-xl bg-emerald-50 dark:bg-emerald-950/40 border border-emerald-200 dark:border-emerald-800 px-3 py-1.5 text-xs font-medium text-emerald-700 dark:text-emerald-300"
                        >
                          <ShieldCheck className="h-3.5 w-3.5" />
                          Verify
                        </button>
                      )}
                      {(task.status === 'failed' || task.status === 'cancelled') && (
                          <button
                            type="button"
                            onClick={() => handleResume(task)}
                            className="inline-flex items-center gap-1 rounded-xl bg-sky-50 dark:bg-sky-950/50 border border-sky-200 dark:border-sky-700 px-3 py-1.5 text-xs font-medium text-blue-700 dark:text-sky-300"
                          >
                            <Play className="h-3.5 w-3.5" />
                            Resume
                          </button>
                        )}
                      {task.status === 'pending' && task.approved && (
                        <button
                          type="button"
                          onClick={() => handleRun(task.id)}
                          className="inline-flex items-center gap-1 rounded-xl bg-sky-50 dark:bg-sky-950/50 border border-sky-200 dark:border-sky-700 px-3 py-1.5 text-xs font-medium text-blue-700 dark:text-sky-300"
                        >
                          <Play className="h-3.5 w-3.5" />
                          Run
                        </button>
                      )}
                      {(task.status === 'pending' || task.status === 'running') && (
                        <button
                          type="button"
                          onClick={() => handleCancel(task.id)}
                          className="inline-flex items-center gap-1 rounded-xl border border-slate-200 dark:border-slate-700 px-3 py-1.5 text-xs font-medium text-amber-600 dark:text-amber-400 hover:bg-amber-50 dark:hover:bg-amber-950/30"
                        >
                          <Square className="h-3 w-3" />
                          Stop
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => toggleExpand(task.id)}
                        className="rounded-xl p-1.5 text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800"
                        aria-label="Toggle task details"
                      >
                        {expanded ? (
                          <ChevronUp className="h-4 w-4" />
                        ) : (
                          <ChevronDown className="h-4 w-4" />
                        )}
                      </button>
                      <button
                        type="button"
                        onClick={() => handleDelete(task.id)}
                        className="rounded-xl p-1.5 text-slate-400 hover:text-rose-500 hover:bg-rose-50 dark:hover:bg-rose-950/30"
                        aria-label="Delete task"
                      >
                        <Trash2 className="h-4 w-4" />
                      </button>
                    </div>
                  </div>

                  {expanded && (
                    <div className="border-t border-slate-100 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-950/50 px-4 py-3.5 space-y-3 text-xs">
                      {task.description && (
                        <p className="text-slate-600 dark:text-slate-300 whitespace-pre-wrap">
                          {task.description}
                        </p>
                      )}
                      {task.result_text && (
                        <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3 text-slate-700 dark:text-slate-200 whitespace-pre-wrap">
                          {task.result_text}
                        </div>
                      )}
                      {['completed', 'completed_unverified', 'needs_review', 'failed'].includes(task.status) &&
                        (task.result_data?.artifacts || [])
                          .filter((a) => a?.type === 'project_bundle' && a?.file_id)
                          .map((art) => {
                            const isOpening = openingWorkspaceFileId === art.file_id;
                            return (
                              <div key={art.file_id} className="flex flex-wrap items-center gap-2">
                                <button
                                  type="button"
                                  disabled={Boolean(openingWorkspaceFileId)}
                                  onClick={() =>
                                    handleOpenInWorkspace(
                                      art.file_id,
                                      (art.filename || art.name || '').replace(/\.zip$/i, '')
                                    )
                                  }
                                  className="inline-flex items-center gap-1.5 rounded-lg bg-violet-50 dark:bg-violet-950/50 border border-violet-200 dark:border-violet-700 px-3 py-1.5 text-xs font-medium text-violet-700 dark:text-violet-300 hover:bg-violet-100 dark:hover:bg-violet-900/40 disabled:opacity-50"
                                >
                                  {isOpening ? (
                                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                  ) : (
                                    <Code2 className="h-3.5 w-3.5" />
                                  )}
                                  {isOpening ? 'Opening in Code Workspace...' : 'Open in Code Workspace'}
                                </button>
                                {workspaceHandoffFeedback?.fileId === art.file_id && (
                                  <span
                                    className={`text-[11px] font-medium ${
                                      workspaceHandoffFeedback.type === 'ok'
                                        ? 'text-emerald-700 dark:text-emerald-300'
                                        : 'text-rose-600 dark:text-rose-400'
                                    }`}
                                  >
                                    {workspaceHandoffFeedback.text}
                                  </span>
                                )}
                              </div>
                            );
                          })}
                      {detail?.subtasks?.length > 0 && (
                        <div className="space-y-1.5">
                          <div className="font-semibold text-slate-700 dark:text-slate-300">
                            Steps
                          </div>
                          {detail.subtasks.map((sub) => (
                            <div
                              key={sub.id}
                              className="flex items-center justify-between rounded-lg bg-white dark:bg-slate-900 border border-slate-200/70 dark:border-slate-800 px-3 py-2"
                            >
                              <span className="text-slate-700 dark:text-slate-200 truncate">
                                {sub.title}
                              </span>
                              <span className="capitalize text-[11px] font-medium text-slate-500">
                                {sub.status}
                              </span>
                            </div>
                          ))}
                        </div>
                      )}
                      {detail?.history?.length > 0 && (
                        <div className="space-y-1.5">
                          <div className="font-semibold text-slate-700 dark:text-slate-300">
                            Execution Trace ({detail.history.length})
                          </div>
                          <div className="max-h-40 overflow-y-auto space-y-1 rounded-lg border border-slate-200/70 dark:border-slate-800 bg-white dark:bg-slate-900 p-2">
                            {detail.history.slice(-15).map((ev, i) => (
                              <div key={ev.id || i} className="flex items-start justify-between gap-2 text-[11px] border-b last:border-b-0 border-slate-100 dark:border-slate-800 pb-1 last:pb-0">
                                <span className="text-slate-700 dark:text-slate-200">
                                  <strong className="font-mono text-[10px] text-violet-600 dark:text-violet-400">
                                    {ev.event_type || ev.status}
                                  </strong>{' '}
                                  {ev.message || ''}
                                </span>
                                <span className="shrink-0 text-[10px] text-slate-400 font-mono">
                                  {ev.latency_ms ? `${ev.latency_ms}ms` : ev.status}
                                </span>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
