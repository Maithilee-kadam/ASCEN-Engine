export const TERMINAL_TASK_EVENTS = new Set([
  'task_completed',
  'task_completed_unverified',
  'task_needs_review',
  'task_failed',
  'task_cancelled',
]);

export const TERMINAL_TASK_STATUSES = new Set([
  'completed',
  'completed_unverified',
  'needs_review',
  'failed',
  'cancelled',
]);

function dedupeById(items) {
  if (!Array.isArray(items)) return [];
  const seen = new Set();
  const out = [];
  for (const item of items) {
    if (!item || !item.id || seen.has(item.id)) continue;
    seen.add(item.id);
    out.push(item);
  }
  return out;
}

/**
 * Safely merges a freshly fetched task detail payload into detailMap,
 * preserving order and preventing duplicate subtask entries.
 */
export function mergeTaskDetail(prevDetailMap, detail) {
  if (!detail?.id) return prevDetailMap;
  const safeDetail = {
    ...detail,
    subtasks: dedupeById(detail.subtasks),
  };
  return {
    ...prevDetailMap,
    [detail.id]: safeDetail,
  };
}

/**
 * Pure reducer helper applying a live WebSocket task event to both the
 * summary task list and expanded task detail map without dropping subtask
 * progress/completion/failure events or creating duplicate entries.
 */
export function applyLiveTaskEvent(prevTasks, prevDetailMap, liveTaskEvent) {
  const safeTasks = Array.isArray(prevTasks) ? prevTasks : [];
  const safeDetailMap = prevDetailMap && typeof prevDetailMap === 'object' ? prevDetailMap : {};

  if (!liveTaskEvent?.data) {
    return {
      nextTasks: safeTasks,
      nextDetailMap: safeDetailMap,
      refreshDetailTaskId: null,
      clearRecoveryTaskId: null,
      recoveryParentTaskId: null,
    };
  }

  const { event, data } = liveTaskEvent;
  if (event === 'task_recovery' && data.parent_task_id) {
    return {
      nextTasks: safeTasks,
      nextDetailMap: safeDetailMap,
      refreshDetailTaskId: null,
      clearRecoveryTaskId: null,
      recoveryParentTaskId: data.parent_task_id,
    };
  }

  if (!data.id || typeof event !== 'string' || !event.startsWith('task_')) {
    return {
      nextTasks: safeTasks,
      nextDetailMap: safeDetailMap,
      refreshDetailTaskId: null,
      clearRecoveryTaskId: null,
      recoveryParentTaskId: null,
    };
  }

  // Subtask event: update expanded parent detail map (never silently drop!)
  if (data.parent_task_id) {
    const parentId = data.parent_task_id;
    const existingDetail = safeDetailMap[parentId];
    let nextDetailMap = safeDetailMap;
    let nextTasks = safeTasks;

    if (existingDetail) {
      const currentSubs = dedupeById(existingDetail.subtasks);
      const subIdx = currentSubs.findIndex((s) => s.id === data.id);
      const updatedSubs =
        subIdx === -1
          ? [...currentSubs, data]
          : currentSubs.map((s, i) => (i === subIdx ? { ...s, ...data } : s));

      nextDetailMap = {
        ...safeDetailMap,
        [parentId]: {
          ...existingDetail,
          subtasks: updatedSubs,
        },
      };

      // Keep non-terminal parent progress bar synchronized with subtask completion
      if (updatedSubs.length > 0) {
        const doneCount = updatedSubs.filter((s) => TERMINAL_TASK_STATUSES.has(s.status)).length;
        const derivedProgress = Math.round((doneCount / updatedSubs.length) * 100);
        const parentIdx = safeTasks.findIndex((t) => t.id === parentId);
        if (parentIdx !== -1 && !TERMINAL_TASK_STATUSES.has(safeTasks[parentIdx].status)) {
          const curProgress = safeTasks[parentIdx].progress || 0;
          if (derivedProgress > curProgress) {
            nextTasks = [...safeTasks];
            nextTasks[parentIdx] = {
              ...safeTasks[parentIdx],
              progress: Math.min(derivedProgress, 99),
            };
          }
        }
      }
    }

    return {
      nextTasks,
      nextDetailMap,
      refreshDetailTaskId: null,
      clearRecoveryTaskId: null,
      recoveryParentTaskId: null,
    };
  }

  // Parent task event: upsert task list and keep expanded detail synchronized
  const isTerminal =
    TERMINAL_TASK_EVENTS.has(event) || TERMINAL_TASK_STATUSES.has(data.status);

  const idx = safeTasks.findIndex((t) => t.id === data.id);
  let nextTasks;
  if (idx === -1) {
    nextTasks = dedupeById([data, ...safeTasks]);
  } else {
    nextTasks = [...safeTasks];
    nextTasks[idx] = { ...nextTasks[idx], ...data };
  }

  let nextDetailMap = safeDetailMap;
  if (safeDetailMap[data.id]) {
    nextDetailMap = {
      ...safeDetailMap,
      [data.id]: {
        ...safeDetailMap[data.id],
        ...data,
        subtasks: dedupeById(safeDetailMap[data.id].subtasks),
      },
    };
  }

  return {
    nextTasks,
    nextDetailMap,
    refreshDetailTaskId: isTerminal ? data.id : null,
    clearRecoveryTaskId: isTerminal ? data.id : null,
    recoveryParentTaskId: null,
  };
}
