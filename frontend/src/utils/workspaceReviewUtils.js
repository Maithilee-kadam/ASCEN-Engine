/**
 * Pure helpers for Phase 4 pre-approval integration warnings & task continuation status.
 * Strictly read-only presentation logic — never blocks approval for advisory warnings
 * and never alters backend limits or workflows.
 */

const CATEGORY_LABELS = {
  unwired_component: 'Unwired Component',
  unwired_page: 'Unwired Page',
  unwired_context: 'Unwired Context',
  unwired_provider: 'Unwired Provider',
  unwired_hook: 'Unwired Hook',
  unwired_route: 'Unwired Route',
  unregistered_router: 'Unregistered Router',
  unregistered_blueprint: 'Unregistered Blueprint',
  unmounted_router: 'Unmounted Router',
  outside_component_scan: 'Outside Component Scan',
};

const CONTINUABLE_STOP_REASONS = new Set([
  'task_tokens',
  'task_turns',
  'max_turns_exceeded',
]);

export function formatWarningCategory(category) {
  const key = String(category || '').trim().toLowerCase();
  if (!key) return 'Integration Warning';
  if (CATEGORY_LABELS[key]) return CATEGORY_LABELS[key];
  return key
    .split('_')
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
}

export function extractReviewDiagnostics(workspace) {
  // Prefer verification attached to the active staged batch so re-verification clears stale warnings
  const stagedVer = workspace?.staged_changes?.verification;
  const ver =
    stagedVer && typeof stagedVer === 'object'
      ? stagedVer
      : workspace?.last_verification && typeof workspace.last_verification === 'object'
        ? workspace.last_verification
        : null;

  if (!ver) {
    return {
      overallStatus: null,
      passed: null,
      integrationWarnings: [],
      requiredFailures: [],
      advisoryChecks: [],
      warningCount: 0,
      failureCount: 0,
      blocksApply: false,
      hasAlerts: false,
    };
  }

  const rawWarnings = Array.isArray(ver.integration_warnings) ? ver.integration_warnings : [];
  const integrationWarnings = rawWarnings
    .filter((w) => w && typeof w === 'object')
    .map((w) => ({
      file_path: String(w.file_path || ''),
      category: String(w.category || 'integration_warning'),
      severity: String(w.severity || 'warning'),
      message: String(w.message || 'Newly created file may not be integrated into the application.'),
      suggested_action: String(w.suggested_action || ''),
      related_entry_points: Array.isArray(w.related_entry_points)
        ? w.related_entry_points.filter((p) => typeof p === 'string' && p)
        : [],
    }));

  const rawFailed = Array.isArray(ver.failed_checks) ? ver.failed_checks : [];
  const requiredFailures = rawFailed.filter((c) => c && typeof c === 'object' && c.required !== false);
  const advisoryChecks = rawFailed.filter((c) => c && typeof c === 'object' && c.required === false);

  return {
    overallStatus: ver.overall_status ? String(ver.overall_status) : null,
    passed: typeof ver.passed === 'boolean' ? ver.passed : null,
    integrationWarnings,
    requiredFailures,
    advisoryChecks,
    warningCount: integrationWarnings.length,
    failureCount: requiredFailures.length,
    // Advisory integration warnings NEVER block user approval
    blocksApply: false,
    hasAlerts: integrationWarnings.length > 0 || requiredFailures.length > 0,
  };
}

export function shortTaskId(taskId) {
  if (!taskId || typeof taskId !== 'string') return '';
  return taskId.length > 8 ? taskId.slice(0, 8) : taskId;
}

export function buildContinuationStatus(input = {}) {
  const stopReason = String(input.stopReason || '').trim();
  const resumable = input.resumable !== false;
  const continuationAvailable = input.continuationAvailable;
  const continuationIndex = Number(input.continuationIndex || 0);
  const maxContinuations = Number(input.maxContinuations || 3);
  const currentPhase = input.currentPhase ? String(input.currentPhase) : '';
  const nextRequiredAction = input.nextRequiredAction ? String(input.nextRequiredAction) : '';
  const parentTaskId = input.parentTaskId ? String(input.parentTaskId) : '';
  const activeTaskId = input.activeTaskId ? String(input.activeTaskId) : '';
  const rawMessage = input.message ? String(input.message) : '';
  const continuedByTaskId = input.continuedByTaskId ? String(input.continuedByTaskId) : '';

  if (parentTaskId && !stopReason && input.isRunning) {
    return {
      kind: 'running_continuation',
      canResume: false,
      buttonLabel: null,
      title: `Continuation #${continuationIndex || 1} running`,
      detail: `Parent task ${shortTaskId(parentTaskId)} → active task ${shortTaskId(activeTaskId)}.`,
    };
  }

  if (continuedByTaskId) {
    return {
      kind: 'already_continued',
      canResume: false,
      buttonLabel: null,
      title: 'Already continued',
      detail: `This task was continued under task ${shortTaskId(continuedByTaskId)}.`,
    };
  }

  if (stopReason === 'daily_user_tokens') {
    return {
      kind: 'daily_budget_exhausted',
      canResume: false,
      buttonLabel: null,
      title: 'Daily token budget exhausted',
      detail: 'Continuation is unavailable until your daily token budget resets or becomes available.',
    };
  }

  if (
    stopReason === 'continuation_limit_reached' ||
    (CONTINUABLE_STOP_REASONS.has(stopReason) && continuationAvailable === false && continuationIndex >= maxContinuations)
  ) {
    return {
      kind: 'continuation_limit_reached',
      canResume: false,
      buttonLabel: null,
      title: 'Continuation limit reached',
      detail: `Maximum automatic continuations (${maxContinuations}) reached. Review staged changes and start a narrower request.`,
    };
  }

  if (CONTINUABLE_STOP_REASONS.has(stopReason) && resumable && continuationAvailable !== false) {
    const reasonLabel =
      stopReason === 'task_tokens'
        ? 'Per-task token limit reached.'
        : 'Per-task turn limit reached.';
    const phaseNote = currentPhase ? ` Stopped in phase "${currentPhase}".` : '';
    const nextNote = nextRequiredAction ? ` Next: ${nextRequiredAction}` : '';
    const depthNote =
      maxContinuations > 0 ? ` (continuation ${continuationIndex + 1}/${maxContinuations})` : '';
    return {
      kind: 'continuation_available',
      canResume: true,
      buttonLabel: 'Continue',
      title: `${reasonLabel}${depthNote}`,
      detail: `Staged changes and checkpoint preserved.${phaseNote}${nextNote}`,
    };
  }

  if (!resumable) {
    return {
      kind: 'unavailable',
      canResume: false,
      buttonLabel: null,
      title: 'Continuation unavailable',
      detail: rawMessage || 'This stopped run cannot be resumed automatically.',
    };
  }

  return {
    kind: 'interrupted_resumable',
    canResume: true,
    buttonLabel: 'Resume',
    title: 'Interrupted run can resume from checkpoint.',
    detail: nextRequiredAction || '',
  };
}
