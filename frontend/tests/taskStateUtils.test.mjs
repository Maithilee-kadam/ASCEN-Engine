import assert from 'node:assert/strict';
import test from 'node:test';

import {
  applyLiveTaskEvent,
  mergeTaskDetail,
} from '../src/utils/taskStateUtils.js';

function makeInitialState() {
  const parent = {
    id: 'goal-1',
    title: 'Goal: E-Commerce App',
    status: 'running',
    progress: 10,
  };
  const detailMap = {
    'goal-1': {
      ...parent,
      subtasks: [
        { id: 'sub-1', parent_task_id: 'goal-1', title: 'Plan project', status: 'running', progress: 20 },
        { id: 'sub-2', parent_task_id: 'goal-1', title: 'Build backend', status: 'pending', progress: 0 },
        { id: 'sub-3', parent_task_id: 'goal-1', title: 'Build frontend', status: 'pending', progress: 0 },
        { id: 'sub-4', parent_task_id: 'goal-1', title: 'Verify & package', status: 'pending', progress: 0 },
      ],
    },
  };
  return { tasks: [parent], detailMap };
}

test('subtask progress events update expanded details and advance non-terminal parent progress', () => {
  const { tasks, detailMap } = makeInitialState();
  const res = applyLiveTaskEvent(tasks, detailMap, {
    event: 'task_running',
    data: { id: 'sub-1', parent_task_id: 'goal-1', status: 'running', progress: 65 },
  });
  assert.equal(res.nextDetailMap['goal-1'].subtasks[0].status, 'running');
  assert.equal(res.nextDetailMap['goal-1'].subtasks[0].progress, 65);
  assert.equal(res.nextDetailMap['goal-1'].subtasks.length, 4);
  assert.equal(res.refreshDetailTaskId, null);
  // Progress never regresses below existing 10%
  assert.equal(res.nextTasks[0].progress, 10);
});

test('subtask completion and failure events update matching subtask without being discarded', () => {
  let { tasks, detailMap } = makeInitialState();

  const r1 = applyLiveTaskEvent(tasks, detailMap, {
    event: 'task_completed',
    data: { id: 'sub-1', parent_task_id: 'goal-1', status: 'completed', progress: 100 },
  });
  assert.equal(r1.nextDetailMap['goal-1'].subtasks[0].status, 'completed');
  // 1 of 4 subtasks complete -> derived parent progress 25%
  assert.equal(r1.nextTasks[0].progress, 25);

  const r2 = applyLiveTaskEvent(r1.nextTasks, r1.nextDetailMap, {
    event: 'task_failed',
    data: { id: 'sub-2', parent_task_id: 'goal-1', status: 'failed', error_message: 'Timeout' },
  });
  assert.equal(r2.nextDetailMap['goal-1'].subtasks[1].status, 'failed');
  assert.equal(r2.nextDetailMap['goal-1'].subtasks[1].error_message, 'Timeout');
  assert.equal(r2.nextTasks[0].progress, 50);
  // Subtask failure does NOT falsely trigger parent detail overwrite with subtask ID
  assert.equal(r2.clearRecoveryTaskId, null);
});

test('parent task completion triggers expanded detail refresh and clears recovery state', () => {
  const { tasks, detailMap } = makeInitialState();
  const res = applyLiveTaskEvent(tasks, detailMap, {
    event: 'task_completed',
    data: { id: 'goal-1', status: 'completed', progress: 100, result_text: 'Done!' },
  });
  assert.equal(res.nextTasks[0].status, 'completed');
  assert.equal(res.nextTasks[0].progress, 100);
  assert.equal(res.nextDetailMap['goal-1'].status, 'completed');
  assert.equal(res.nextDetailMap['goal-1'].result_text, 'Done!');
  assert.equal(res.refreshDetailTaskId, 'goal-1');
  assert.equal(res.clearRecoveryTaskId, 'goal-1');
});

test('parent task failure and cancellation synchronize status, error, and request detail refresh', () => {
  const { tasks, detailMap } = makeInitialState();

  const failed = applyLiveTaskEvent(tasks, detailMap, {
    event: 'task_failed',
    data: { id: 'goal-1', status: 'failed', error_message: 'Verification failed' },
  });
  assert.equal(failed.nextTasks[0].status, 'failed');
  assert.equal(failed.nextTasks[0].error_message, 'Verification failed');
  assert.equal(failed.nextDetailMap['goal-1'].status, 'failed');
  assert.equal(failed.refreshDetailTaskId, 'goal-1');
  assert.equal(failed.clearRecoveryTaskId, 'goal-1');

  const cancelled = applyLiveTaskEvent(tasks, detailMap, {
    event: 'task_cancelled',
    data: { id: 'goal-1', status: 'cancelled' },
  });
  assert.equal(cancelled.nextTasks[0].status, 'cancelled');
  assert.equal(cancelled.nextDetailMap['goal-1'].status, 'cancelled');
  assert.equal(cancelled.refreshDetailTaskId, 'goal-1');
  assert.equal(cancelled.clearRecoveryTaskId, 'goal-1');
});

test('duplicate parent and subtask WebSocket events do not create duplicates', () => {
  let { tasks, detailMap } = makeInitialState();

  // Duplicate parent event
  for (let i = 0; i < 3; i += 1) {
    const r = applyLiveTaskEvent(tasks, detailMap, {
      event: 'task_running',
      data: { id: 'goal-1', status: 'running', progress: 30 },
    });
    tasks = r.nextTasks;
    detailMap = r.nextDetailMap;
  }
  assert.equal(tasks.length, 1);

  // Duplicate new subtask event
  for (let i = 0; i < 3; i += 1) {
    const r = applyLiveTaskEvent(tasks, detailMap, {
      event: 'task_created',
      data: { id: 'sub-5', parent_task_id: 'goal-1', title: 'New step', status: 'pending' },
    });
    tasks = r.nextTasks;
    detailMap = r.nextDetailMap;
  }
  assert.equal(detailMap['goal-1'].subtasks.length, 5);
  assert.equal(
    detailMap['goal-1'].subtasks.filter((s) => s.id === 'sub-5').length,
    1
  );

  // mergeTaskDetail also deduplicates fetched subtasks while preserving order
  const merged = mergeTaskDetail(detailMap, {
    id: 'goal-1',
    status: 'completed',
    subtasks: [
      { id: 'sub-1', title: 'Plan project', status: 'completed' },
      { id: 'sub-1', title: 'Plan project dup', status: 'completed' },
      { id: 'sub-2', title: 'Build backend', status: 'completed' },
    ],
  });
  assert.deepEqual(
    merged['goal-1'].subtasks.map((s) => s.id),
    ['sub-1', 'sub-2']
  );
});

test('handles recovery, null, and malformed events gracefully without throwing', () => {
  const { tasks, detailMap } = makeInitialState();

  const rec = applyLiveTaskEvent(tasks, detailMap, {
    event: 'task_recovery',
    data: { parent_task_id: 'goal-1', attempt: 2 },
  });
  assert.equal(rec.recoveryParentTaskId, 'goal-1');
  assert.equal(rec.nextTasks, tasks);

  for (const bad of [null, undefined, {}, { event: 'ping', data: {} }, { event: 'task_running', data: {} }]) {
    const out = applyLiveTaskEvent(tasks, detailMap, bad);
    assert.equal(out.nextTasks, tasks);
    assert.equal(out.nextDetailMap, detailMap);
    assert.equal(out.refreshDetailTaskId, null);
  }
});
