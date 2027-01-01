import assert from 'node:assert/strict';
import test from 'node:test';

import {
  buildContinuationStatus,
  extractReviewDiagnostics,
  formatWarningCategory,
  shortTaskId,
} from '../src/utils/workspaceReviewUtils.js';

test('extracts single and multiple integration warnings with category labels', () => {
  const ws = {
    staged_changes: {
      status: 'pending',
      verification: {
        overall_status: 'PARTIALLY VERIFIED',
        passed: true,
        failed_checks: [],
        integration_warnings: [
          {
            file_path: 'frontend/src/components/Carousel.jsx',
            category: 'unwired_component',
            severity: 'warning',
            message: 'New component is not reachable from entry point.',
            suggested_action: 'Import and render Carousel in App.jsx.',
            related_entry_points: ['frontend/src/App.jsx'],
          },
          {
            file_path: 'frontend/src/pages/LoginPage.jsx',
            category: 'unwired_page',
            severity: 'warning',
            message: 'New page is not registered in the router.',
            suggested_action: 'Register LoginPage in App.jsx routes.',
            related_entry_points: ['frontend/src/App.jsx'],
          },
          {
            file_path: 'backend/app/api/items.py',
            category: 'unregistered_router',
            severity: 'warning',
            message: 'Router not included.',
            suggested_action: 'Call app.include_router(items_router).',
            related_entry_points: ['backend/app/main.py'],
          },
        ],
      },
    },
  };

  const diag = extractReviewDiagnostics(ws);
  assert.equal(diag.warningCount, 3);
  assert.equal(diag.failureCount, 0);
  assert.equal(diag.blocksApply, false);
  assert.equal(diag.hasAlerts, true);
  assert.equal(formatWarningCategory(diag.integrationWarnings[0].category), 'Unwired Component');
  assert.equal(formatWarningCategory(diag.integrationWarnings[1].category), 'Unwired Page');
  assert.equal(formatWarningCategory(diag.integrationWarnings[2].category), 'Unregistered Router');
  assert.equal(diag.integrationWarnings[0].suggested_action, 'Import and render Carousel in App.jsx.');
});

test('handles empty, missing, null, and malformed warning payloads gracefully', () => {
  for (const ws of [null, undefined, {}, { staged_changes: {} }, { staged_changes: { verification: { integration_warnings: null, failed_checks: 'bad' } } }]) {
    const diag = extractReviewDiagnostics(ws);
    assert.deepEqual(diag.integrationWarnings, []);
    assert.deepEqual(diag.requiredFailures, []);
    assert.equal(diag.warningCount, 0);
    assert.equal(diag.failureCount, 0);
    assert.equal(diag.blocksApply, false);
    assert.equal(diag.hasAlerts, false);
  }
});

test('distinguishes advisory integration warnings from required verification failures', () => {
  const ws = {
    staged_changes: {
      verification: {
        overall_status: 'FAILED',
        passed: false,
        failed_checks: [
          { name: 'python_syntax', detail: 'SyntaxError line 4', required: true },
          { name: 'no_placeholders', detail: 'TODO found', required: false },
        ],
        integration_warnings: [
          {
            file_path: 'frontend/src/context/AuthContext.jsx',
            category: 'unwired_provider',
            severity: 'warning',
            message: 'AuthProvider is not rendered.',
            suggested_action: 'Wrap root with <AuthProvider>.',
          },
        ],
      },
    },
  };

  const diag = extractReviewDiagnostics(ws);
  assert.equal(diag.failureCount, 1);
  assert.equal(diag.warningCount, 1);
  assert.equal(diag.requiredFailures[0].name, 'python_syntax');
  assert.equal(diag.advisoryChecks[0].name, 'no_placeholders');
  assert.equal(diag.blocksApply, false);
  assert.equal(diag.hasAlerts, true);
});

test('warnings disappear after re-verification clears staged_changes.verification even if last_verification is stale', () => {
  const ws = {
    last_verification: {
      integration_warnings: [
        { file_path: 'frontend/src/components/Carousel.jsx', category: 'unwired_component' },
      ],
    },
    staged_changes: {
      status: 'pending',
      verification: {
        overall_status: 'PARTIALLY VERIFIED',
        passed: true,
        failed_checks: [],
        integration_warnings: [],
      },
    },
  };

  const diag = extractReviewDiagnostics(ws);
  assert.equal(diag.warningCount, 0);
  assert.equal(diag.failureCount, 0);
  assert.equal(diag.hasAlerts, false);
});

test('builds distinct continuation statuses for per-task vs daily exhaustion, depth limit, and running continuation', () => {
  // Per-task token exhaustion -> resumable with Continue button
  const taskTok = buildContinuationStatus({
    stopReason: 'task_tokens',
    resumable: true,
    continuationAvailable: true,
    continuationIndex: 0,
    maxContinuations: 3,
    currentPhase: 'integrate',
    nextRequiredAction: 'Wire Carousel.jsx into App.jsx.',
  });
  assert.equal(taskTok.kind, 'continuation_available');
  assert.equal(taskTok.canResume, true);
  assert.equal(taskTok.buttonLabel, 'Continue');
  assert.match(taskTok.title, /token limit/i);
  assert.match(taskTok.detail, /Carousel\.jsx/);

  // Per-task turn exhaustion -> resumable with Continue button
  const taskTurn = buildContinuationStatus({
    stopReason: 'max_turns_exceeded',
    resumable: true,
    continuationAvailable: true,
    continuationIndex: 1,
    maxContinuations: 3,
  });
  assert.equal(taskTurn.kind, 'continuation_available');
  assert.equal(taskTurn.canResume, true);
  assert.match(taskTurn.title, /continuation 2\/3/i);

  // Daily budget exhaustion -> NOT resumable, clear message
  const daily = buildContinuationStatus({
    stopReason: 'daily_user_tokens',
    resumable: false,
    continuationAvailable: false,
  });
  assert.equal(daily.kind, 'daily_budget_exhausted');
  assert.equal(daily.canResume, false);
  assert.equal(daily.buttonLabel, null);
  assert.match(daily.detail, /daily token budget/i);

  // Continuation limit reached -> NOT resumable
  const capped = buildContinuationStatus({
    stopReason: 'task_tokens',
    resumable: false,
    continuationAvailable: false,
    continuationIndex: 3,
    maxContinuations: 3,
  });
  assert.equal(capped.kind, 'continuation_limit_reached');
  assert.equal(capped.canResume, false);

  // Running continuation shows parent/child IDs clearly
  const running = buildContinuationStatus({
    parentTaskId: '12345678-aaaa-bbbb-cccc-000000000001',
    activeTaskId: '87654321-aaaa-bbbb-cccc-000000000002',
    continuationIndex: 2,
    isRunning: true,
  });
  assert.equal(running.kind, 'running_continuation');
  assert.match(running.title, /Continuation #2/);
  assert.match(running.detail, /12345678/);
  assert.match(running.detail, /87654321/);
  assert.equal(shortTaskId('12345678-aaaa'), '12345678');

  // Existing normal interrupted resume preserved
  const intr = buildContinuationStatus({ stopReason: 'cancelled', resumable: true });
  assert.equal(intr.kind, 'interrupted_resumable');
  assert.equal(intr.canResume, true);
  assert.equal(intr.buttonLabel, 'Resume');
});
