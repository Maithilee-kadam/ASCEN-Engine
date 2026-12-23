import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from sqlalchemy.orm import Session
from app.core.exceptions import (
    AllProvidersFailedError,
    BudgetExceededError,
    ConfigurationError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    QuotaExhaustedError,
    TaskCancelledError,
)
from app.core.logging import logger
from app.database.models import ModelConfiguration, Task, TaskExecutionHistory
from app.integrations.base import ChatMessage, ProviderChatResponse
from app.router.omni_router import (
    OmniRouter,
    RouteAttemptEvent,
    get_active_cooldown,
    mark_cooldown,
    omni_router,
)
from app.router.token_budget import (
    TokenBudgetService,
    estimate_input_tokens,
    token_budget_service,
)
from app.security.api_keys import mark_dynamic_key_used, use_api_key_user
from app.tasks.events import task_event_bus
from app.tasks.manager import cancellation_registry, task_manager

OutputValidator = Callable[[str], Optional[str]]


@dataclass
class FailureClassification:
    category: str
    strategy: str  # immediate_failover | cooldown_and_failover | abort_cancelled
    cooldown_seconds: float = 0.0
    is_daily_quota: bool = False
    scope_provider: bool = False
    safe_reason: str = "Temporary service issue"


def classify_failure(exc: Exception) -> FailureClassification:
    """Classifies provider, output, and tool failures into explicit recovery strategies."""
    if isinstance(exc, TaskCancelledError):
        return FailureClassification(
            category="cancelled",
            strategy="abort_cancelled",
            safe_reason="Cancelled by user",
        )
    if isinstance(exc, ProviderRateLimitError):
        return FailureClassification(
            category="daily_quota_exhausted" if exc.is_daily_quota else "rate_limit",
            strategy="cooldown_and_failover",
            cooldown_seconds=exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
            is_daily_quota=exc.is_daily_quota,
            scope_provider=exc.scope_provider,
            safe_reason="Usage quota reached" if exc.is_daily_quota else "Rate limit reached",
        )
    if isinstance(exc, ProviderTimeoutError):
        return FailureClassification(
            category="timeout",
            strategy="immediate_failover",
            safe_reason="Request timed out",
        )
    if isinstance(exc, ProviderError):
        code = (exc.error_code or "").lower()
        detail_low = (exc.internal_detail or "").lower()
        if code == "unsupported_model" or "model_not_supported" in detail_low or "http 410" in detail_low or "http 404" in detail_low:
            return FailureClassification(
                category="unsupported_model",
                strategy="cooldown_and_failover",
                cooldown_seconds=21600.0,  # 6h cooldown for known unsupported/deprecated models
                safe_reason="Model unavailable",
            )
        if code == "provider_billing_required":
            return FailureClassification(
                category="billing_required",
                strategy="cooldown_and_failover",
                cooldown_seconds=3600.0,
                safe_reason="Account billing required",
            )
        if code == "provider_auth_error":
            return FailureClassification(
                category="auth_error",
                strategy="cooldown_and_failover",
                cooldown_seconds=1800.0,
                safe_reason="Credential validation failed",
            )
        if code == "empty_content":
            return FailureClassification(
                category="empty_response",
                strategy="immediate_failover",
                safe_reason="Empty response returned",
            )
        if code == "malformed_output":
            return FailureClassification(
                category="malformed_output",
                strategy="immediate_failover",
                safe_reason="Output format was invalid",
            )
        if code == "incomplete_result":
            return FailureClassification(
                category="incomplete_result",
                strategy="immediate_failover",
                safe_reason="Returned output was incomplete",
            )
        if "http 5" in detail_low:
            return FailureClassification(
                category="http_5xx",
                strategy="immediate_failover",
                safe_reason="Upstream server error",
            )
        if any(k in detail_low for k in ("connect", "network", "dns", "reset", "unreachable")):
            return FailureClassification(
                category="connection_error",
                strategy="immediate_failover",
                safe_reason="Connection failed",
            )
        return FailureClassification(
            category="provider_error",
            strategy="immediate_failover",
            safe_reason="Service error occurred",
        )
    return FailureClassification(
        category="tool_error",
        strategy="immediate_failover",
        safe_reason="Step execution error",
    )


def default_output_validator(text: str, *, expect_files: bool = False) -> Optional[str]:
    """Returns a failure reason string if output is empty, malformed, or incomplete; else None."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "empty_content: Model returned blank output."
    # Detect raw hallucinated tool-call JSON leaking into task step outputs
    if re.search(r'"action"\s*:\s*"[^"]*(?:text2im|dalle)[^"]*"', cleaned, re.IGNORECASE):
        return "malformed_output: Model returned raw tool-call JSON instead of task output."
    if expect_files:
        from app.agent.project_builder import parse_multi_file_output
        parsed = parse_multi_file_output(cleaned)
        if not parsed:
            return "incomplete_result: Expected structured multi-file output (=== FILE: path ===) but received none."
    return None


@dataclass
class SafeFileStaging:
    """Task-scoped staging area preserving previous successful file versions
    and preventing a fallback attempt from clobbering unrelated completed files.
    """

    files: dict[str, str] = field(default_factory=dict)
    owners: dict[str, str] = field(default_factory=dict)
    versions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def stage_and_merge(
        self,
        *,
        task_id: str,
        candidate_files: dict[str, str],
        allow_overwrite_other_task: bool = False,
    ) -> dict[str, Any]:
        accepted: list[str] = []
        skipped_conflicts: list[str] = []
        for rel_path, content in candidate_files.items():
            if not (content or "").strip():
                continue
            existing_owner = self.owners.get(rel_path)
            if existing_owner and existing_owner != task_id and not allow_overwrite_other_task:
                skipped_conflicts.append(rel_path)
                continue
            sha = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
            prev_list = self.versions.setdefault(rel_path, [])
            if self.files.get(rel_path) != content:
                prev_list.append(
                    {
                        "version": len(prev_list) + 1,
                        "task_id": task_id,
                        "sha256": sha,
                        "bytes": len(content.encode("utf-8")),
                    }
                )
            self.files[rel_path] = content
            self.owners[rel_path] = task_id
            accepted.append(rel_path)
        return {"accepted": accepted, "skipped_conflicts": skipped_conflicts}

    def manifest(self) -> list[dict[str, Any]]:
        return [
            {
                "path": p,
                "owner_task_id": self.owners.get(p),
                "version": len(self.versions.get(p) or []),
                "bytes": len(self.files[p].encode("utf-8")),
            }
            for p in sorted(self.files.keys())
        ]


def build_persistent_checkpoint(
    *,
    original_request: str,
    project_id: Optional[str],
    parent_task_id: Optional[str],
    task_id: str,
    step_key: str,
    plan_steps: list[dict[str, Any]],
    completed_subtasks: list[str],
    remaining_work: list[str],
    dependencies: list[str],
    staged_manifest: list[dict[str, Any]],
    previous_failure_reason: Optional[str],
    attempt: int,
    recovery_active: bool,
) -> dict[str, Any]:
    """Builds a secret-free persistent checkpoint saved before each model attempt."""
    return {
        "original_request": (original_request or "")[:1000],
        "project_id": project_id,
        "parent_task_id": parent_task_id,
        "task_id": task_id,
        "step_key": step_key,
        "plan_steps": plan_steps,
        "completed_subtasks": list(completed_subtasks),
        "remaining_work": list(remaining_work),
        "dependencies": list(dependencies),
        "generated_files": staged_manifest,
        "previous_failure_reason": previous_failure_reason,
        "attempt": attempt,
        "recovery_active": recovery_active,
    }


def recover_unfinished_tasks(db: Session) -> int:
    """Called on backend startup: marks any interrupted `running` autonomous tasks
    as resumable `failed` while preserving all completed subtasks, checkpoints, and files.
    """
    stuck = (
        db.query(Task)
        .filter(Task.status == "running")
        .all()
    )
    recovered = 0
    for task in stuck:
        task.status = "failed"
        task.error_message = (
            "Task was interrupted by a server restart. Use Resume to continue from the last completed checkpoint."
        )
        cp = dict(task.checkpoint_json or {})
        cp["interrupted_by_restart"] = True
        cp["recovery_active"] = False
        task.checkpoint_json = cp
        db.add(
            TaskExecutionHistory(
                task_id=task.id,
                event_type="restart_recovery_pending",
                status="failed",
                message="Interrupted by server restart; ready to resume from checkpoint.",
                checkpoint_json=cp,
            )
        )
        recovered += 1
    if recovered:
        db.commit()
        logger.warning(f"Startup recovery flagged {recovered} interrupted task(s) as resumable.")
    return recovered


class TaskFailoverEngine:
    """Multi-model task-level failover coordinator.

    Uses the existing OmniRouter & dynamic DB model registry, never hardcodes
    models, enforces capability permissions & ALLOW_PAID_FALLBACK=false, persists
    checkpoints BEFORE every model attempt, validates output completeness, and
    forwards preserved task context + previous failure reason to fallback models.
    """

    def __init__(
        self,
        router: Optional[OmniRouter] = None,
        budget: Optional[TokenBudgetService] = None,
    ) -> None:
        self.router = router or omni_router
        self.budget = budget or token_budget_service

    def _select_candidates(
        self, db: Session, capability: str, user_id: Optional[str] = None
    ) -> tuple[list[ModelConfiguration], bool, bool, bool]:
        eligible, had_configured, had_quota, had_rate = self.router._select_eligible(
            db, capability, user_id=user_id
        )
        seen: set[tuple[str, str]] = {(c.provider, c.model_id) for c in eligible}
        if capability in ("reasoning", "code"):
            chat_eligible, c2, q2, r2 = self.router._select_eligible(
                db, "chat", user_id=user_id
            )
            had_configured = had_configured or c2
            had_quota = had_quota or q2
            had_rate = had_rate or r2
            for cfg in chat_eligible:
                pair = (cfg.provider, cfg.model_id)
                if pair not in seen:
                    eligible.append(cfg)
                    seen.add(pair)
        return eligible, had_configured, had_quota, had_rate

    async def execute_step_with_failover(
        self,
        db: Session,
        *,
        task_obj: Task,
        parent_task: Optional[Task],
        user_id: str,
        capability: str,
        system_prompt: str,
        user_prompt: str,
        original_request: str,
        plan_steps: list[dict[str, Any]],
        completed_subtasks: list[str],
        remaining_work: list[str],
        staging: SafeFileStaging,
        max_tokens: int = 1800,
        temperature: float = 0.5,
        output_validator: Optional[OutputValidator] = None,
    ) -> ProviderChatResponse:
        eligible, had_configured, had_quota, had_rate = self._select_candidates(
            db, capability, user_id=user_id
        )
        if not eligible:
            self.router._raise_if_none(capability, had_configured, had_quota, had_rate)

        step_key = str((task_obj.context_json or {}).get("key") or task_obj.id[:8])
        last_error: Optional[Exception] = None
        last_reason: Optional[str] = None
        attempt_num = 0
        attempted_pairs: set[tuple[str, str]] = set()

        # Check & reserve conservative input estimate + capped output tokens and 1 logical
        # turn before any failover attempt (never triggers paid fallback).
        preflight_messages = [
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="user", content=user_prompt),
        ]
        reservation = self.budget.check_and_reserve(
            db,
            user_id=user_id,
            task_id=task_obj.id,
            estimated_input_tokens=estimate_input_tokens(preflight_messages),
            requested_max_output_tokens=max_tokens,
            reserve_turn=True,
        )
        effective_max_tokens = reservation.effective_max_output_tokens or max_tokens
        try:
            for idx, cfg in enumerate(eligible):
                # Cooperative user cancellation check before every attempt
                if cancellation_registry.is_cancelled(task_obj.id) or (
                    parent_task and cancellation_registry.is_cancelled(parent_task.id)
                ):
                    raise TaskCancelledError()

                pair = (cfg.provider, cfg.model_id)
                if pair in attempted_pairs:
                    continue

                cooldown = get_active_cooldown(cfg.provider, cfg.model_id)
                if cooldown is not None:
                    rem_sec, reason = cooldown
                    logger.info(
                        f"TaskFailover skipped {cfg.provider}/{cfg.model_id}: "
                        f"cooldown active ({int(rem_sec)}s, reason={reason})."
                    )
                    continue

                provider = self.router.registry.get(cfg.provider)
                if provider is None:
                    continue

                attempt_num += 1
                attempted_pairs.add(pair)
                is_recovery = attempt_num > 1

                # 1. Persist complete secret-free checkpoint BEFORE calling the model
                checkpoint = build_persistent_checkpoint(
                    original_request=original_request,
                    project_id=task_obj.project_id,
                    parent_task_id=parent_task.id if parent_task else None,
                    task_id=task_obj.id,
                    step_key=step_key,
                    plan_steps=plan_steps,
                    completed_subtasks=completed_subtasks,
                    remaining_work=remaining_work,
                    dependencies=list(task_obj.dependencies or []),
                    staged_manifest=staging.manifest(),
                    previous_failure_reason=last_reason,
                    attempt=attempt_num,
                    recovery_active=is_recovery,
                )
                task_obj.checkpoint_json = checkpoint
                db.commit()

                task_manager.add_history(
                    db,
                    task_id=task_obj.id,
                    event_type="task_recovery_attempt" if is_recovery else "task_model_attempt",
                    status="running",
                    message=(
                        f"Automatic recovery attempt {attempt_num}."
                        if is_recovery
                        else f"Executing step (attempt {attempt_num})."
                    ),
                    provider_internal=cfg.provider,
                    model_internal=cfg.model_id,
                    attempt=attempt_num,
                    checkpoint_json=checkpoint,
                )

                # Notify UI cleanly during automatic recovery (NO provider/model names!)
                if is_recovery:
                    await task_event_bus.broadcast(
                        user_id,
                        "task_recovery",
                        {
                            "task_id": task_obj.id,
                            "parent_task_id": parent_task.id if parent_task else None,
                            "status": "recovering",
                            "message": "Automatically recovering this step from the last checkpoint...",
                        },
                    )

                # 2. Enrich prompt with recovery continuation context when failing over
                effective_prompt = user_prompt
                if is_recovery and last_reason:
                    staged_list = ", ".join(m["path"] for m in staging.manifest()[:20]) or "none yet"
                    effective_prompt = (
                        f"[Recovery context: A previous attempt could not finish ({last_reason}). "
                        f"Completed subtasks: {', '.join(completed_subtasks) or 'none'}. "
                        f"Existing saved files (do NOT overwrite unrelated files): {staged_list}. "
                        "Continue and complete ONLY the current step cleanly.]\n\n"
                        f"{user_prompt}"
                    )

                try:
                    with use_api_key_user(user_id):
                        response = await provider.generate_chat(
                            messages=[
                                ChatMessage(role="system", content=system_prompt),
                                ChatMessage(role="user", content=effective_prompt),
                            ],
                            model_id=cfg.model_id,
                            timeout_seconds=cfg.timeout_seconds,
                            temperature=temperature,
                            max_tokens=effective_max_tokens,
                        )

                    # Re-check cancellation after network call returns
                    if cancellation_registry.is_cancelled(task_obj.id) or (
                        parent_task and cancellation_registry.is_cancelled(parent_task.id)
                    ):
                        raise TaskCancelledError()

                    # 3. Validate response completeness/format BEFORE accepting
                    val_err = (
                        output_validator(response.content)
                        if output_validator
                        else default_output_validator(response.content)
                    )
                    if val_err:
                        err_code = val_err.split(":", 1)[0].strip() if ":" in val_err else "malformed_output"
                        raise ProviderError(
                            error_code=err_code,
                            internal_detail=f"{cfg.provider}/{cfg.model_id} rejected by output validator: {val_err}",
                            retryable=False,
                        )

                    mark_dynamic_key_used(db, cfg.provider, user_id=user_id)
                    self.budget.reconcile_and_release(
                        reservation,
                        lambda: self.router.tracker.record(
                            db,
                            provider=cfg.provider,
                            model_id=cfg.model_id,
                            capability=capability,
                            tier=cfg.tier,
                            user_id=user_id,
                            conversation_id=task_obj.conversation_id,
                            task_id=task_obj.id,
                            tokens_in=response.tokens_in,
                            tokens_out=response.tokens_out,
                            tokens_thinking=response.tokens_thinking,
                            tokens_cached=response.tokens_cached,
                            latency_ms=response.latency_ms,
                            success=True,
                            was_fallback=is_recovery,
                        ),
                    )
                    done_cp = dict(checkpoint)
                    done_cp["recovery_active"] = False
                    done_cp["output_chars"] = len(response.content)
                    done_cp["tokens_out"] = response.tokens_out
                    done_cp["latency_ms"] = response.latency_ms
                    task_obj.checkpoint_json = done_cp
                    db.commit()
                    return response

                except (TaskCancelledError, BudgetExceededError):
                    raise
                except Exception as exc:
                    fc = classify_failure(exc)
                    last_error = exc
                    last_reason = fc.safe_reason
                    if fc.strategy == "cooldown_and_failover" and fc.cooldown_seconds > 0:
                        mark_cooldown(
                            cfg.provider,
                            cfg.model_id,
                            fc.cooldown_seconds,
                            is_daily_quota=fc.is_daily_quota,
                            scope_provider=fc.scope_provider,
                        )
                    self.router.tracker.record(
                        db,
                        provider=cfg.provider,
                        model_id=cfg.model_id,
                        capability=capability,
                        tier=cfg.tier,
                        user_id=user_id,
                        conversation_id=task_obj.conversation_id,
                        task_id=task_obj.id,
                        tokens_in=0,
                        tokens_out=0,
                        tokens_thinking=0,
                        tokens_cached=0,
                        success=False,
                        error_code=fc.category,
                        was_fallback=is_recovery,
                    )
                    logger.warning(
                        f"TaskFailover [{step_key}] {cfg.provider}/{cfg.model_id} "
                        f"category={fc.category} strategy={fc.strategy} attempt={attempt_num}"
                    )
                    if fc.strategy == "abort_cancelled":
                        raise TaskCancelledError()

            if attempt_num == 0 and had_quota:
                raise QuotaExhaustedError()
            raise AllProvidersFailedError(
                internal_detail=f"All eligible models failed for task step '{step_key}'. Last: {last_error}"
            )
        finally:
            self.budget.release_reservation(reservation)


task_failover = TaskFailoverEngine()
