import asyncio
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable, Optional
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import (
    AllProvidersFailedError,
    BudgetExceededError,
    ConfigurationError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    QuotaExhaustedError,
)
from app.core.logging import logger
from app.database.models import ModelConfiguration
from app.integrations.base import (
    ChatMessage,
    ProviderChatResponse,
    ProviderEmbeddingResponse,
    ProviderImageResponse,
    ProviderRerankResponse,
    ToolDefinition,
)
from app.integrations.provider_catalog import is_non_text_generation_model
from app.integrations.registry import ProviderRegistry, provider_registry
from app.router.quota import QuotaTracker, quota_tracker
from app.router.token_budget import (
    TokenBudgetService,
    estimate_input_tokens,
    token_budget_service,
)
from app.security.api_keys import (
    clear_dynamic_key_cooldowns,
    get_dynamic_key_cooldown,
    get_effective_key_source,
    is_capability_allowed_for_provider,
    is_provider_enabled,
    list_active_dynamic_key_ids,
    mark_dynamic_key_cooldown,
    mark_dynamic_key_used,
    use_api_key_id,
    use_api_key_user,
)

# In-memory cooldown table: {key: (expires_at_epoch, reason)}
# Keys are either "{provider}:{model_id}" (model cooldown) or "{provider}:*" (free-pool cooldown).
_PROVIDER_COOLDOWNS: dict[str, tuple[float, str]] = {}


def mark_cooldown(
    provider: str,
    model_id: str,
    duration_seconds: float,
    *,
    is_daily_quota: bool = False,
    scope_provider: bool = False,
) -> None:
    """Marks a model or provider free pool temporarily unavailable until reset."""
    ttl = min(max(float(duration_seconds or 60.0), 15.0), 86400.0)
    expires_at = time.time() + ttl
    reason = "daily_quota" if is_daily_quota else "rate_limit"
    key = f"{provider}:*" if scope_provider else f"{provider}:{model_id}"
    _PROVIDER_COOLDOWNS[key] = (expires_at, reason)
    logger.warning(
        f"OmniRouter cooldown set [{key}] reason={reason} ttl={int(ttl)}s"
    )


def get_active_cooldown(provider: str, model_id: str) -> Optional[tuple[float, str]]:
    """Returns (remaining_seconds, reason) if model or provider is on cooldown."""
    now = time.time()
    for key in (f"{provider}:*", f"{provider}:{model_id}"):
        entry = _PROVIDER_COOLDOWNS.get(key)
        if not entry:
            continue
        expires_at, reason = entry
        remaining = expires_at - now
        if remaining > 0:
            return remaining, reason
        _PROVIDER_COOLDOWNS.pop(key, None)
    return None


def clear_cooldowns() -> None:
    _PROVIDER_COOLDOWNS.clear()
    clear_dynamic_key_cooldowns()


def _is_key_auth_error(exc: Exception) -> bool:
    code = str(getattr(exc, "error_code", "") or "").lower()
    return code in ("auth_error", "invalid_api_key", "unauthorized", "forbidden")


def _is_key_rotatable_error(exc: Exception) -> bool:
    if isinstance(exc, ProviderRateLimitError):
        return True
    code = str(getattr(exc, "error_code", "") or "").lower()
    return code in ("auth_error", "invalid_api_key", "unauthorized", "quota_exhausted", "rate_limit", "forbidden")


def _should_cooldown_dynamic_key(exc: Exception, *, has_more_keys: bool) -> bool:
    """Decide whether an error should cool down the entire dynamic API key.

    A single-model rate limit or daily quota exhaustion (scope_provider=False)
    must NOT poison a user's only API key and block every other model on that
    provider. Only cool down the key when:
    - the key itself failed authentication/authorization, OR
    - the provider explicitly scoped the rate limit across the whole provider/pool, OR
    - another key is available for immediate rotation.
    """
    if not _is_key_rotatable_error(exc):
        return False
    if _is_key_auth_error(exc):
        return True
    if isinstance(exc, ProviderRateLimitError):
        return bool(exc.scope_provider) or has_more_keys
    return has_more_keys


def _classify_cooled_keys(provider: str, user_id: Optional[str], capability: Optional[str]) -> tuple[bool, bool]:
    """Returns (has_daily_quota_cooldown, has_rate_limit_cooldown) across cooled dynamic keys."""
    saw_daily = False
    saw_rate = False
    for kid in list_active_dynamic_key_ids(provider, user_id=user_id, capability=capability, include_cooled=True):
        cd = get_dynamic_key_cooldown(kid)
        if not cd:
            continue
        _, reason = cd
        if reason == "daily_quota":
            saw_daily = True
        else:
            saw_rate = True
    return saw_daily, saw_rate


def _key_candidates_for_provider(provider: str, user_id: Optional[str], capability: Optional[str] = None) -> list[Optional[str]]:
    active_ids = list_active_dynamic_key_ids(provider, user_id=user_id, capability=capability)
    if active_ids:
        return list(active_ids)
    # If all dynamic keys for this provider are currently cooled down, fall back to none so
    # callers using env/keyless providers still work and callers with only cooled dynamic keys
    # naturally fail over to the next provider/model.
    if list_active_dynamic_key_ids(provider, user_id=user_id, capability=capability, include_cooled=True):
        return []
    return [None]


@dataclass
class RouteAttemptEvent:
    provider: str
    model_id: str
    attempt: int
    status: str  # trying | success | failed | skipped
    detail: str
    latency_ms: Optional[int] = None


AttemptCallback = Callable[[RouteAttemptEvent], Awaitable[None]]


class OmniRouter:
    """Internal multi-model intelligent router with automatic failover.

    Guarantees:
    - Never exposes provider/model identifiers to end-user error messages.
    - Never silently falls back to paid-tier models when free quotas are exhausted.
    - Respects per-provider daily quotas and rate limits.
    - Prevents infinite retry loops.
    - Preserves full message context across backup retries.
    """

    def __init__(
        self,
        registry: Optional[ProviderRegistry] = None,
        tracker: Optional[QuotaTracker] = None,
        budget: Optional[TokenBudgetService] = None,
    ) -> None:
        self.registry = registry or provider_registry
        self.tracker = tracker or quota_tracker
        self.budget = budget or (
            TokenBudgetService(tracker=self.tracker)
            if tracker is not None
            else token_budget_service
        )

    def _get_candidates(self, db: Session, capability: str) -> list[ModelConfiguration]:
        settings = get_settings()
        candidates = (
            db.query(ModelConfiguration)
            .filter(
                ModelConfiguration.capability == capability,
                ModelConfiguration.is_enabled.is_(True),
            )
            .order_by(ModelConfiguration.priority.asc())
            .all()
        )
        # Fallback to general chat candidates for reasoning/code if none configured
        if not candidates and capability in ("reasoning", "code"):
            candidates = (
                db.query(ModelConfiguration)
                .filter(
                    ModelConfiguration.capability == "chat",
                    ModelConfiguration.is_enabled.is_(True),
                )
                .order_by(ModelConfiguration.priority.asc())
                .all()
            )
        # Enforce strict no-silent-paid-fallback policy
        if not settings.ALLOW_PAID_FALLBACK:
            candidates = [c for c in candidates if c.tier == "free"]
        return candidates

    def _select_eligible(
        self,
        db: Session,
        capability: str,
        user_id: Optional[str] = None,
    ) -> tuple[list[ModelConfiguration], bool, bool, bool]:
        """Returns (eligible_candidates, had_configured_provider, had_quota_exhausted, had_rate_limited)."""
        candidates = self._get_candidates(db, capability)
        eligible: list[ModelConfiguration] = []
        had_configured = False
        had_quota_exhausted = False
        had_rate_limited = False

        with use_api_key_user(user_id):
            for cfg in candidates:
                if capability in ("chat", "code", "reasoning", "vision") and is_non_text_generation_model(cfg.model_id):
                    logger.info(
                        f"OmniRouter skipped {cfg.provider}/{cfg.model_id}: "
                        f"incompatible non-text model for capability='{capability}'."
                    )
                    continue
                if not is_provider_enabled(cfg.provider):
                    continue
                provider = self.registry.get(cfg.provider)
                if provider is None or not provider.is_configured():
                    continue
                # Respect active key permissions/capabilities when a key is configured
                if get_effective_key_source(cfg.provider, user_id=user_id) != "none" and not is_capability_allowed_for_provider(
                    cfg.provider, capability, user_id=user_id
                ):
                    logger.info(
                        f"OmniRouter skipped {cfg.provider}/{cfg.model_id}: capability '{capability}' not permitted by key."
                    )
                    continue
                had_configured = True
                # Skip models/providers temporarily marked unavailable from HTTP 429 or daily quota exhaustion
                cooldown = get_active_cooldown(cfg.provider, cfg.model_id)
                if cooldown is not None:
                    rem_sec, reason = cooldown
                    if reason == "daily_quota":
                        had_quota_exhausted = True
                    else:
                        had_rate_limited = True
                    logger.info(
                        f"OmniRouter skipped {cfg.provider}/{cfg.model_id}: "
                        f"cooldown active ({int(rem_sec)}s remaining, reason={reason})."
                    )
                    continue
                if not self.tracker.has_quota(
                    db,
                    cfg.provider,
                    cfg.daily_limit,
                    model_id=cfg.model_id,
                ):
                    had_quota_exhausted = True
                    logger.info(
                        f"OmniRouter skipped {cfg.provider}/{cfg.model_id}: daily free quota exhausted."
                    )
                    continue
                eligible.append(cfg)

        return eligible, had_configured, had_quota_exhausted, had_rate_limited

    def _raise_if_none(
        self,
        capability: str,
        had_configured: bool,
        had_quota_exhausted: bool,
        had_rate_limited: bool = False,
    ) -> None:
        if had_quota_exhausted and not had_configured:
            raise QuotaExhaustedError()
        if had_quota_exhausted:
            raise QuotaExhaustedError(
                internal_detail=f"All configured free-tier quotas exhausted for capability={capability}."
            )
        if had_rate_limited:
            raise AllProvidersFailedError(
                message=(
                    "All available AI services are temporarily busy due to rate limits. "
                    "Please try again shortly."
                ),
                internal_detail=f"All configured providers are on rate-limit cooldown for capability={capability}.",
            )
        raise ConfigurationError(
            internal_detail=f"No configured hosted provider available for capability={capability}."
        )

    def _raise_when_no_attempts(
        self,
        capability: str,
        *,
        had_quota_exhausted: bool,
        had_rate_limited: bool,
        default_detail: str,
    ) -> None:
        if had_quota_exhausted:
            raise QuotaExhaustedError(
                internal_detail=f"All eligible providers skipped due to quota exhaustion for capability={capability}. {default_detail}"
            )
        if had_rate_limited:
            raise AllProvidersFailedError(
                message=(
                    "All available AI services are temporarily busy due to rate limits. "
                    "Please try again shortly."
                ),
                internal_detail=f"All eligible providers skipped due to rate-limit cooldown for capability={capability}. {default_detail}",
            )
        raise AllProvidersFailedError(internal_detail=default_detail)

    async def route_chat(
        self,
        db: Session,
        messages: list[ChatMessage],
        capability: str = "chat",
        user_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        task_id: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 1500,
        on_attempt: Optional[AttemptCallback] = None,
    ) -> ProviderChatResponse:
        settings = get_settings()
        eligible, had_configured, had_quota_exhausted, had_rate_limited = self._select_eligible(
            db, capability, user_id=user_id
        )
        # Deduplicate while preserving priority order. For reasoning/code, append
        # eligible 'chat' candidates whose keys permit 'chat' so that if all code-only
        # providers hit rate limits/daily quotas mid-request, failover continues seamlessly.
        seen_pairs: set[tuple[str, str]] = {(c.provider, c.model_id) for c in eligible}
        if capability in ("reasoning", "code"):
            chat_eligible, c2, q2, r2 = self._select_eligible(db, "chat", user_id=user_id)
            had_configured = had_configured or c2
            had_quota_exhausted = had_quota_exhausted or q2
            had_rate_limited = had_rate_limited or r2
            for cfg_chat in chat_eligible:
                pair = (cfg_chat.provider, cfg_chat.model_id)
                if pair not in seen_pairs:
                    eligible.append(cfg_chat)
                    seen_pairs.add(pair)
        if not eligible:
            self._raise_if_none(
                capability, had_configured, had_quota_exhausted, had_rate_limited
            )

        last_error: Optional[Exception] = None
        attempt_num = 0
        max_attempts = max(len(eligible), 1)
        # Allow a controlled retry per candidate only for transient timeouts (never infinite)
        per_model_retries = min(max(settings.PROVIDER_MAX_RETRIES, 1), 2)

        # Enforce configurable task/turn/daily token budgets BEFORE any provider call.
        # Reserves conservative input estimate + capped max_output_tokens and exactly
        # 1 logical turn across failover/retry attempts.
        est_input = estimate_input_tokens(messages)
        reservation = self.budget.check_and_reserve(
            db,
            user_id=user_id,
            task_id=task_id,
            estimated_input_tokens=est_input,
            requested_max_output_tokens=max_tokens,
            reserve_turn=True,
        )
        effective_max_tokens = reservation.effective_max_output_tokens or max_tokens
        try:
            for idx, cfg in enumerate(eligible):
                provider = self.registry.get(cfg.provider)
                if provider is None:
                    continue
                cooldown = get_active_cooldown(cfg.provider, cfg.model_id)
                if cooldown is not None:
                    rem_sec, reason = cooldown
                    logger.info(
                        f"OmniRouter skipped {cfg.provider}/{cfg.model_id}: "
                        f"cooldown active ({int(rem_sec)}s remaining, reason={reason})."
                    )
                    if on_attempt:
                        await on_attempt(
                            RouteAttemptEvent(
                                provider=cfg.provider,
                                model_id=cfg.model_id,
                                attempt=attempt_num,
                                status="skipped",
                                detail=f"Skipped ({reason} cooldown)",
                            )
                        )
                    continue
                was_fallback = idx > 0
                key_candidates = _key_candidates_for_provider(cfg.provider, user_id, capability)
                if not key_candidates:
                    cd_daily, cd_rate = _classify_cooled_keys(cfg.provider, user_id, capability)
                    had_quota_exhausted = had_quota_exhausted or cd_daily
                    had_rate_limited = had_rate_limited or cd_rate
                    logger.info(
                        f"OmniRouter skipped {cfg.provider}/{cfg.model_id}: all active API keys on cooldown."
                    )
                    continue

                for k_idx, active_key_id in enumerate(key_candidates):
                    key_is_fallback = was_fallback or k_idx > 0
                    has_more_keys = k_idx + 1 < len(key_candidates)
                    for retry in range(per_model_retries):
                        attempt_num += 1
                        if on_attempt:
                            await on_attempt(
                                RouteAttemptEvent(
                                    provider=cfg.provider,
                                    model_id=cfg.model_id,
                                    attempt=attempt_num,
                                    status="trying",
                                    detail=f"Routing attempt {attempt_num} ({'backup' if key_is_fallback else 'primary'})",
                                )
                            )
                        try:
                            with use_api_key_user(user_id), use_api_key_id(active_key_id):
                                response = await provider.generate_chat(
                                    messages=messages,
                                    model_id=cfg.model_id,
                                    timeout_seconds=cfg.timeout_seconds,
                                    temperature=temperature,
                                    max_tokens=effective_max_tokens,
                                )
                            mark_dynamic_key_used(db, cfg.provider, user_id=user_id, key_id=active_key_id)
                            self.budget.reconcile_and_release(
                                reservation,
                                lambda: self.tracker.record(
                                    db,
                                    provider=cfg.provider,
                                    model_id=cfg.model_id,
                                    capability=capability,
                                    tier=cfg.tier,
                                    user_id=user_id,
                                    conversation_id=conversation_id,
                                    task_id=task_id,
                                    tokens_in=response.tokens_in,
                                    tokens_out=response.tokens_out,
                                    tokens_thinking=response.tokens_thinking,
                                    tokens_cached=response.tokens_cached,
                                    latency_ms=response.latency_ms,
                                    success=True,
                                    was_fallback=key_is_fallback,
                                ),
                            )
                            if on_attempt:
                                await on_attempt(
                                    RouteAttemptEvent(
                                        provider=cfg.provider,
                                        model_id=cfg.model_id,
                                        attempt=attempt_num,
                                        status="success",
                                        detail="Response received",
                                        latency_ms=response.latency_ms,
                                    )
                                )
                            return response
                        except BudgetExceededError:
                            raise
                        except (ProviderTimeoutError, ProviderRateLimitError, ProviderError) as exc:
                            last_error = exc
                            if active_key_id and _should_cooldown_dynamic_key(exc, has_more_keys=has_more_keys):
                                ttl = (
                                    (exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0))
                                    if isinstance(exc, ProviderRateLimitError)
                                    else 300.0
                                )
                                mark_dynamic_key_cooldown(
                                    active_key_id,
                                    ttl,
                                    reason="daily_quota" if getattr(exc, "is_daily_quota", False) else exc.error_code,
                                )
                            if isinstance(exc, ProviderRateLimitError) and not (active_key_id and has_more_keys):
                                mark_cooldown(
                                    cfg.provider,
                                    cfg.model_id,
                                    exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
                                    is_daily_quota=exc.is_daily_quota,
                                    scope_provider=exc.scope_provider,
                                )
                            elif exc.error_code in ("unsupported_model", "model_not_found"):
                                mark_cooldown(
                                    cfg.provider,
                                    cfg.model_id,
                                    3600.0,
                                    is_daily_quota=False,
                                    scope_provider=False,
                                )
                            self.tracker.record(
                                db,
                                provider=cfg.provider,
                                model_id=cfg.model_id,
                                capability=capability,
                                tier=cfg.tier,
                                user_id=user_id,
                                conversation_id=conversation_id,
                                task_id=task_id,
                                tokens_in=0,
                                tokens_out=0,
                                tokens_thinking=0,
                                tokens_cached=0,
                                success=False,
                                error_code=exc.error_code,
                                was_fallback=key_is_fallback,
                            )
                            logger.warning(
                                f"OmniRouter failover trigger [{cfg.provider}/{cfg.model_id}] "
                                f"attempt={attempt_num}: {exc.internal_detail}"
                            )
                            if on_attempt:
                                await on_attempt(
                                    RouteAttemptEvent(
                                        provider=cfg.provider,
                                        model_id=cfg.model_id,
                                        attempt=attempt_num,
                                        status="failed",
                                        detail=f"Attempt failed ({exc.error_code}); checking backup",
                                    )
                                )
                            if active_key_id and has_more_keys and _is_key_rotatable_error(exc):
                                break
                            # Fail over immediately when another eligible backup candidate exists
                            # (never stall 90s retrying the same slow/timed-out model before trying backup).
                            # Only retry the same model once on transient timeout when it is the last candidate.
                            has_backup_remaining = has_more_keys or any(
                                get_active_cooldown(nxt.provider, nxt.model_id) is None
                                for nxt in eligible[idx + 1 :]
                            )
                            if (
                                not isinstance(exc, ProviderTimeoutError)
                                or not exc.retryable
                                or has_backup_remaining
                            ):
                                break
                            if retry + 1 < per_model_retries:
                                await asyncio.sleep(0.15 * (retry + 1))
                    if not (active_key_id and has_more_keys and _is_key_rotatable_error(last_error)):
                        break

            if attempt_num == 0 and last_error is None:
                self._raise_when_no_attempts(
                    capability,
                    had_quota_exhausted=had_quota_exhausted,
                    had_rate_limited=had_rate_limited,
                    default_detail=f"All {max_attempts} candidates skipped for {capability}.",
                )
            raise AllProvidersFailedError(
                internal_detail=f"All {max_attempts} candidates failed for {capability}. Last: {last_error}"
            )
        finally:
            self.budget.release_reservation(reservation)

    async def route_chat_stream(
        self,
        db: Session,
        messages: list[ChatMessage],
        capability: str = "chat",
        user_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        task_id: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 1500,
    ) -> AsyncIterator[dict[str, Any]]:
        """Streams a chat turn via OmniRouter with failover before the first chunk.

        - Preserves P0 non-text filtering, cooldowns, ALLOW_PAID_FALLBACK=False, and budgets.
        - If a provider fails BEFORE emitting text, fails over seamlessly to the next free backup.
        - If a provider fails AFTER emitting text, stops and yields a safe `partial_error` event
          instead of stitching two different models' half-answers together.
        - Providers without native streaming fall back automatically via `BaseAIProvider.stream_chat()`.
        """
        eligible, had_configured, had_quota_exhausted, had_rate_limited = self._select_eligible(
            db, capability, user_id=user_id
        )
        seen_pairs: set[tuple[str, str]] = {(c.provider, c.model_id) for c in eligible}
        if capability in ("reasoning", "code"):
            chat_eligible, c2, q2, r2 = self._select_eligible(db, "chat", user_id=user_id)
            had_configured = had_configured or c2
            had_quota_exhausted = had_quota_exhausted or q2
            had_rate_limited = had_rate_limited or r2
            for cfg_chat in chat_eligible:
                pair = (cfg_chat.provider, cfg_chat.model_id)
                if pair not in seen_pairs:
                    eligible.append(cfg_chat)
                    seen_pairs.add(pair)
        if not eligible:
            self._raise_if_none(
                capability, had_configured, had_quota_exhausted, had_rate_limited
            )

        est_input = estimate_input_tokens(messages)
        reservation = self.budget.check_and_reserve(
            db,
            user_id=user_id,
            task_id=task_id,
            estimated_input_tokens=est_input,
            requested_max_output_tokens=max_tokens,
            reserve_turn=True,
        )
        effective_max_tokens = reservation.effective_max_output_tokens or max_tokens
        last_error: Optional[Exception] = None

        try:
            for idx, cfg in enumerate(eligible):
                provider = self.registry.get(cfg.provider)
                if provider is None or get_active_cooldown(cfg.provider, cfg.model_id) is not None:
                    continue
                was_fallback = idx > 0
                key_candidates = _key_candidates_for_provider(cfg.provider, user_id, capability)
                if not key_candidates:
                    cd_daily, cd_rate = _classify_cooled_keys(cfg.provider, user_id, capability)
                    had_quota_exhausted = had_quota_exhausted or cd_daily
                    had_rate_limited = had_rate_limited or cd_rate
                    continue
                for k_idx, active_key_id in enumerate(key_candidates):
                    key_is_fallback = was_fallback or k_idx > 0
                    has_more_keys = k_idx + 1 < len(key_candidates)
                    emitted_any = False
                    final_response: Optional[ProviderChatResponse] = None
                    try:
                        with use_api_key_user(user_id), use_api_key_id(active_key_id):
                            async for evt in provider.stream_chat(
                                messages=messages,
                                model_id=cfg.model_id,
                                timeout_seconds=cfg.timeout_seconds,
                                temperature=temperature,
                                max_tokens=effective_max_tokens,
                            ):
                                etype = evt.get("type")
                                if etype == "chunk" and evt.get("text"):
                                    emitted_any = True
                                    yield {"type": "chunk", "text": str(evt["text"])}
                                elif etype == "done" and evt.get("response") is not None:
                                    final_response = evt["response"]
                        if final_response is not None:
                            mark_dynamic_key_used(db, cfg.provider, user_id=user_id, key_id=active_key_id)
                            self.budget.reconcile_and_release(
                                reservation,
                                lambda: self.tracker.record(
                                    db,
                                    provider=cfg.provider,
                                    model_id=cfg.model_id,
                                    capability=capability,
                                    tier=cfg.tier,
                                    user_id=user_id,
                                    conversation_id=conversation_id,
                                    task_id=task_id,
                                    tokens_in=final_response.tokens_in,
                                    tokens_out=final_response.tokens_out,
                                    tokens_thinking=final_response.tokens_thinking,
                                    tokens_cached=final_response.tokens_cached,
                                    latency_ms=final_response.latency_ms,
                                    success=True,
                                    was_fallback=key_is_fallback,
                                ),
                            )
                            yield {"type": "done", "response": final_response}
                            return
                    except BudgetExceededError:
                        raise
                    except (ProviderTimeoutError, ProviderRateLimitError, ProviderError) as exc:
                        last_error = exc
                        if active_key_id and _should_cooldown_dynamic_key(exc, has_more_keys=has_more_keys):
                            ttl = (
                                (exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0))
                                if isinstance(exc, ProviderRateLimitError)
                                else 300.0
                            )
                            mark_dynamic_key_cooldown(
                                active_key_id,
                                ttl,
                                reason="daily_quota" if getattr(exc, "is_daily_quota", False) else exc.error_code,
                            )
                        if isinstance(exc, ProviderRateLimitError) and not (active_key_id and has_more_keys):
                            mark_cooldown(
                                cfg.provider,
                                cfg.model_id,
                                exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
                                is_daily_quota=exc.is_daily_quota,
                                scope_provider=exc.scope_provider,
                            )
                        elif exc.error_code in ("unsupported_model", "model_not_found"):
                            mark_cooldown(
                                cfg.provider,
                                cfg.model_id,
                                3600.0,
                                is_daily_quota=False,
                                scope_provider=False,
                            )
                        self.tracker.record(
                            db,
                            provider=cfg.provider,
                            model_id=cfg.model_id,
                            capability=capability,
                            tier=cfg.tier,
                            user_id=user_id,
                            conversation_id=conversation_id,
                            task_id=task_id,
                            tokens_in=0,
                            tokens_out=0,
                            tokens_thinking=0,
                            tokens_cached=0,
                            success=False,
                            error_code=exc.error_code,
                            was_fallback=key_is_fallback,
                        )
                        logger.warning(
                            f"OmniRouter stream failover [{cfg.provider}/{cfg.model_id}] "
                            f"emitted={emitted_any}: {exc.internal_detail}"
                        )
                        if emitted_any:
                            yield {
                                "type": "partial_error",
                                "message": exc.message,
                                "error_code": exc.error_code,
                            }
                            return
                        if active_key_id and has_more_keys and _is_key_rotatable_error(exc):
                            continue
                        break

            if last_error is None:
                self._raise_when_no_attempts(
                    capability,
                    had_quota_exhausted=had_quota_exhausted,
                    had_rate_limited=had_rate_limited,
                    default_detail=f"All streaming candidates skipped for {capability}.",
                )
            raise AllProvidersFailedError(
                internal_detail=f"All streaming candidates failed for {capability}. Last: {last_error}"
            )
        finally:
            self.budget.release_reservation(reservation)

    async def route_with_tools(
        self,
        db: Session,
        messages: list[ChatMessage],
        tools: list[ToolDefinition],
        capability: str = "code",
        user_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        task_id: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
        preferred_provider: Optional[str] = None,
        preferred_model_id: Optional[str] = None,
        on_attempt: Optional[AttemptCallback] = None,
    ) -> ProviderChatResponse:
        """Routes a tool-calling turn across tool-capable free-tier models.

        Preserves M1 budgets, Phase 1 per-user key isolation, cooldowns, no paid fallback,
        and no Grok. Raises ProviderError(error_code='tools_not_supported') if no eligible
        configured provider supports tool calling so callers can fall back to text mode.
        """
        eligible, had_configured, had_quota_exhausted, had_rate_limited = self._select_eligible(
            db, capability, user_id=user_id
        )
        seen_pairs: set[tuple[str, str]] = {(c.provider, c.model_id) for c in eligible}
        if capability in ("reasoning", "code"):
            chat_eligible, c2, q2, r2 = self._select_eligible(db, "chat", user_id=user_id)
            had_configured = had_configured or c2
            had_quota_exhausted = had_quota_exhausted or q2
            had_rate_limited = had_rate_limited or r2
            for cfg_chat in chat_eligible:
                pair = (cfg_chat.provider, cfg_chat.model_id)
                if pair not in seen_pairs:
                    eligible.append(cfg_chat)
                    seen_pairs.add(pair)

        # Keep only tool-capable providers (and prioritize preferred model when continuing same session)
        tool_candidates: list[ModelConfiguration] = []
        for cfg in eligible:
            prov = self.registry.get(cfg.provider)
            if prov is not None and getattr(prov, "supports_tools", False):
                tool_candidates.append(cfg)

        if preferred_provider:
            def _sort_key(c: ModelConfiguration) -> tuple[int, int]:
                exact = 0 if (c.provider == preferred_provider and (not preferred_model_id or c.model_id == preferred_model_id)) else 1
                same_prov = 0 if c.provider == preferred_provider else 1
                return (exact, same_prov)
            tool_candidates.sort(key=_sort_key)

        if not tool_candidates:
            if not eligible:
                self._raise_if_none(capability, had_configured, had_quota_exhausted, had_rate_limited)
            raise ProviderError(
                message="No currently available AI service supports structured tool calling.",
                status_code=501,
                error_code="tools_not_supported",
                internal_detail=f"No tool-capable provider eligible for capability={capability}.",
                retryable=False,
            )

        # Estimate input tokens including serialized tool schemas conservatively
        import json as _json
        tool_schema_chars = len(_json.dumps([{"name": t.name, "description": t.description, "parameters": t.parameters} for t in tools])) if tools else 0
        est_input = estimate_input_tokens(messages) + (tool_schema_chars // max(int(get_settings().AGENT_ESTIMATED_CHARS_PER_TOKEN), 1))
        reservation = self.budget.check_and_reserve(
            db,
            user_id=user_id,
            task_id=task_id,
            estimated_input_tokens=est_input,
            requested_max_output_tokens=max_tokens,
            reserve_turn=True,
        )
        effective_max_tokens = reservation.effective_max_output_tokens or max_tokens

        last_error: Optional[Exception] = None
        attempt_num = 0
        saw_tools_unsupported = False
        saw_other_error = False
        try:
            for idx, cfg in enumerate(tool_candidates):
                provider = self.registry.get(cfg.provider)
                if provider is None or get_active_cooldown(cfg.provider, cfg.model_id) is not None:
                    continue
                was_fallback = idx > 0
                key_candidates = _key_candidates_for_provider(cfg.provider, user_id, capability)
                if not key_candidates:
                    cd_daily, cd_rate = _classify_cooled_keys(cfg.provider, user_id, capability)
                    had_quota_exhausted = had_quota_exhausted or cd_daily
                    had_rate_limited = had_rate_limited or cd_rate
                    continue
                for k_idx, active_key_id in enumerate(key_candidates):
                    key_is_fallback = was_fallback or k_idx > 0
                    has_more_keys = k_idx + 1 < len(key_candidates)
                    attempt_num += 1
                    if on_attempt:
                        await on_attempt(
                            RouteAttemptEvent(
                                provider=cfg.provider,
                                model_id=cfg.model_id,
                                attempt=attempt_num,
                                status="trying",
                                detail=f"Tool routing attempt {attempt_num} ({'backup' if key_is_fallback else 'primary'})",
                            )
                        )
                    try:
                        with use_api_key_user(user_id), use_api_key_id(active_key_id):
                            response = await provider.generate_with_tools(
                                messages=messages,
                                tools=tools,
                                model_id=cfg.model_id,
                                timeout_seconds=cfg.timeout_seconds,
                                temperature=temperature,
                                max_tokens=effective_max_tokens,
                            )
                        mark_dynamic_key_used(db, cfg.provider, user_id=user_id, key_id=active_key_id)
                        self.budget.reconcile_and_release(
                            reservation,
                            lambda: self.tracker.record(
                                db,
                                provider=cfg.provider,
                                model_id=cfg.model_id,
                                capability=capability,
                                tier=cfg.tier,
                                user_id=user_id,
                                conversation_id=conversation_id,
                                task_id=task_id,
                                tokens_in=response.tokens_in,
                                tokens_out=response.tokens_out,
                                tokens_thinking=response.tokens_thinking,
                                tokens_cached=response.tokens_cached,
                                latency_ms=response.latency_ms,
                                success=True,
                                was_fallback=key_is_fallback,
                            ),
                        )
                        if on_attempt:
                            await on_attempt(
                                RouteAttemptEvent(
                                    provider=cfg.provider,
                                    model_id=cfg.model_id,
                                    attempt=attempt_num,
                                    status="success",
                                    detail="Tool response received",
                                    latency_ms=response.latency_ms,
                                )
                            )
                        return response
                    except BudgetExceededError:
                        raise
                    except (ProviderTimeoutError, ProviderRateLimitError, ProviderError) as exc:
                        last_error = exc
                        if active_key_id and _should_cooldown_dynamic_key(exc, has_more_keys=has_more_keys):
                            ttl = (
                                (exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0))
                                if isinstance(exc, ProviderRateLimitError)
                                else 300.0
                            )
                            mark_dynamic_key_cooldown(
                                active_key_id,
                                ttl,
                                reason="daily_quota" if getattr(exc, "is_daily_quota", False) else exc.error_code,
                            )
                        if isinstance(exc, ProviderRateLimitError) and not (active_key_id and has_more_keys):
                            mark_cooldown(
                                cfg.provider,
                                cfg.model_id,
                                exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
                                is_daily_quota=exc.is_daily_quota,
                                scope_provider=exc.scope_provider,
                            )
                        elif exc.error_code in ("tools_not_supported", "unsupported_model", "model_not_found"):
                            if exc.error_code == "tools_not_supported":
                                saw_tools_unsupported = True
                            else:
                                saw_other_error = True
                            mark_cooldown(cfg.provider, cfg.model_id, 3600.0, is_daily_quota=False, scope_provider=False)
                        else:
                            saw_other_error = True
                        self.tracker.record(
                            db,
                            provider=cfg.provider,
                            model_id=cfg.model_id,
                            capability=capability,
                            tier=cfg.tier,
                            user_id=user_id,
                            conversation_id=conversation_id,
                            task_id=task_id,
                            tokens_in=0,
                            tokens_out=0,
                            tokens_thinking=0,
                            tokens_cached=0,
                            success=False,
                            error_code=exc.error_code,
                            was_fallback=key_is_fallback,
                        )
                        logger.warning(
                            f"OmniRouter tool failover trigger [{cfg.provider}/{cfg.model_id}] "
                            f"attempt={attempt_num}: {exc.internal_detail}"
                        )
                        if on_attempt:
                            await on_attempt(
                                RouteAttemptEvent(
                                    provider=cfg.provider,
                                    model_id=cfg.model_id,
                                    attempt=attempt_num,
                                    status="failed",
                                    detail=f"Attempt failed ({exc.error_code}); checking backup",
                                )
                            )
                        if active_key_id and has_more_keys and _is_key_rotatable_error(exc):
                            continue
                        break
            if saw_tools_unsupported and not saw_other_error:
                raise ProviderError(
                    message="No available model supports structured tool calling.",
                    status_code=501,
                    error_code="tools_not_supported",
                    internal_detail=f"All tool-capable candidates lacked tool support for {capability}.",
                    retryable=False,
                )
            if attempt_num == 0 and last_error is None:
                self._raise_when_no_attempts(
                    capability,
                    had_quota_exhausted=had_quota_exhausted,
                    had_rate_limited=had_rate_limited,
                    default_detail=f"All {len(tool_candidates)} tool-capable candidates skipped for {capability}.",
                )
            raise AllProvidersFailedError(
                internal_detail=f"All {len(tool_candidates)} tool-capable candidates failed for {capability}. Last: {last_error}"
            )
        finally:
            self.budget.release_reservation(reservation)

    async def route_image(
        self,
        db: Session,
        prompt: str,
        width: int = 768,
        height: int = 768,
        user_id: Optional[str] = None,
    ) -> ProviderImageResponse:
        eligible, had_configured, had_quota_exhausted, had_rate_limited = self._select_eligible(db, "image_generation", user_id=user_id)
        if not eligible:
            self._raise_if_none("image_generation", had_configured, had_quota_exhausted, had_rate_limited)

        last_error: Optional[Exception] = None
        for idx, cfg in enumerate(eligible):
            provider = self.registry.get(cfg.provider)
            if provider is None:
                continue
            if get_active_cooldown(cfg.provider, cfg.model_id) is not None:
                continue
            try:
                with use_api_key_user(user_id):
                    res = await provider.generate_image(
                        prompt=prompt,
                        model_id=cfg.model_id,
                        width=width,
                        height=height,
                        timeout_seconds=cfg.timeout_seconds,
                    )
                mark_dynamic_key_used(db, cfg.provider, user_id=user_id)
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="image_generation",
                    tier=cfg.tier,
                    user_id=user_id,
                    latency_ms=res.latency_ms,
                    success=True,
                    was_fallback=idx > 0,
                )
                return res
            except ProviderError as exc:
                last_error = exc
                if isinstance(exc, ProviderRateLimitError):
                    mark_cooldown(
                        cfg.provider,
                        cfg.model_id,
                        exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
                        is_daily_quota=exc.is_daily_quota,
                        scope_provider=exc.scope_provider,
                    )
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="image_generation",
                    tier=cfg.tier,
                    user_id=user_id,
                    success=False,
                    error_code=exc.error_code,
                    was_fallback=idx > 0,
                )
                logger.warning(f"Image failover [{cfg.provider}/{cfg.model_id}]: {exc.internal_detail}")
        raise AllProvidersFailedError(internal_detail=f"Image generation failed: {last_error}")

    async def route_image_edit(
        self,
        db: Session,
        prompt: str,
        reference_image_bytes: bytes,
        reference_mime_type: str,
        *,
        width: int = 768,
        height: int = 768,
        strength: float = 0.55,
        allow_community_provider: bool = False,
        user_id: Optional[str] = None,
    ) -> ProviderImageResponse:
        """Routes reference-photo transformation strictly to providers with `supports_image_edit=True`.

        Guarantees:
        - NEVER falls back silently to text-to-image models (e.g., FLUX.1 Schnell, Pollinations).
        - NEVER sends a user's personal photo to community workers (e.g., AI Horde)
          unless `allow_community_provider=True` is explicitly provided.
        - Enforces ALLOW_PAID_FALLBACK=False and tracks usage honestly.
        """
        eligible, had_configured, had_quota_exhausted, had_rate_limited = self._select_eligible(
            db, "image_generation", user_id=user_id
        )
        edit_candidates: list[tuple[ModelConfiguration, object]] = []
        skipped_for_consent = False
        for cfg in eligible:
            prov = self.registry.get(cfg.provider)
            if prov is None or not getattr(prov, "supports_image_edit", False):
                continue
            if getattr(prov, "requires_community_consent", False) and not allow_community_provider:
                skipped_for_consent = True
                continue
            edit_candidates.append((cfg, prov))

        if not edit_candidates:
            if skipped_for_consent:
                if had_quota_exhausted:
                    msg = (
                        "Cloudflare Workers AI reached its daily free quota (10,000 neurons). "
                        "Try again after the daily UTC reset (00:00 UTC), add another free key in API Keys, "
                        "or enable AI Horde community backup consent."
                    )
                elif had_rate_limited:
                    msg = (
                        "Cloudflare Workers AI is temporarily rate-limited (HTTP 429). "
                        "Wait a moment and try again, or enable AI Horde community backup consent."
                    )
                else:
                    msg = (
                        "No private free reference-image provider is currently available. "
                        "To use the free AI Horde community backup, please explicitly enable community worker consent."
                    )
                raise ProviderError(
                    message=msg,
                    status_code=503,
                    error_code="community_consent_required",
                    internal_detail="All available image_edit providers require explicit community consent.",
                    retryable=False,
                )
            if had_quota_exhausted:
                raise QuotaExhaustedError(
                    internal_detail="All free-tier quotas exhausted for image_edit."
                )
            if had_rate_limited:
                raise AllProvidersFailedError(
                    message="Reference-image transformation services are temporarily rate-limited. Please try again shortly.",
                    internal_detail="All compatible image_edit providers are on cooldown.",
                )
            raise ConfigurationError(
                message=(
                    "No compatible free reference-image transformation provider is configured. "
                    "Regular text-to-image generation cannot be used as a fallback for photo transformation."
                ),
                internal_detail="No configured provider has supports_image_edit=True.",
            )

        last_error: Optional[Exception] = None
        for idx, (cfg, provider) in enumerate(edit_candidates):
            if get_active_cooldown(cfg.provider, cfg.model_id) is not None:
                continue
            try:
                with use_api_key_user(user_id):
                    res = await provider.edit_image(
                        prompt=prompt,
                        reference_image_bytes=reference_image_bytes,
                        reference_mime_type=reference_mime_type,
                        model_id=cfg.model_id,
                        width=width,
                        height=height,
                        strength=strength,
                        timeout_seconds=max(float(cfg.timeout_seconds or 90.0), 90.0),
                    )
                mark_dynamic_key_used(db, cfg.provider, user_id=user_id)
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=res.model_id,
                    capability="image_edit",
                    tier=cfg.tier,
                    user_id=user_id,
                    latency_ms=res.latency_ms,
                    success=True,
                    was_fallback=idx > 0,
                )
                return res
            except ProviderError as exc:
                last_error = exc
                if isinstance(exc, ProviderRateLimitError):
                    mark_cooldown(
                        cfg.provider,
                        cfg.model_id,
                        exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
                        is_daily_quota=exc.is_daily_quota,
                        scope_provider=exc.scope_provider,
                    )
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="image_edit",
                    tier=cfg.tier,
                    user_id=user_id,
                    success=False,
                    error_code=exc.error_code,
                    was_fallback=idx > 0,
                )
                logger.warning(f"Image edit failover [{cfg.provider}/{cfg.model_id}]: {exc.internal_detail}")

        if skipped_for_consent:
            is_daily_limit = isinstance(last_error, ProviderRateLimitError) and last_error.is_daily_quota
            is_rate_limit = isinstance(last_error, ProviderRateLimitError) and not last_error.is_daily_quota
            if is_daily_limit:
                msg = (
                    "Cloudflare Workers AI reached its daily free quota (10,000 neurons). "
                    "No new image was generated. Try again after 00:00 UTC, add another free key in API Keys, "
                    "or enable AI Horde community backup consent."
                )
            elif is_rate_limit:
                msg = (
                    "Cloudflare Workers AI is temporarily rate-limited (HTTP 429). "
                    "No new image was generated. Please wait a moment and try again, "
                    "or enable AI Horde community backup consent."
                )
            else:
                msg = (
                    "Primary private image transformation failed. No new image was generated. "
                    "Enable community worker consent to allow the free AI Horde backup, or try again shortly."
                )
            raise ProviderError(
                message=msg,
                status_code=503,
                error_code="community_consent_required",
                internal_detail=f"Primary image_edit failed ({last_error}); backup requires consent.",
                retryable=False,
            )
        raise AllProvidersFailedError(
            message="Reference-photo transformation failed across available free compatible providers. Please try again shortly.",
            internal_detail=f"Image edit failed: {last_error}",
        )

    def _raise_tts_failure(
        self,
        failures: list[tuple[str, str, Exception]],
        had_quota_exhausted: bool = False,
        had_rate_limited: bool = False,
    ) -> None:
        summary = "; ".join(
            f"{prov}/{mid}:{getattr(exc, 'error_code', type(exc).__name__)}"
            for prov, mid, exc in failures
        )
        detail = f"Text-to-speech failed ({summary})."
        codes = {getattr(exc, "error_code", "") for _, _, exc in failures}

        if had_quota_exhausted or ("daily_quota_exhausted" in codes and not (codes - {"daily_quota_exhausted", "rate_limited"})):
            raise QuotaExhaustedError(
                message=(
                    "The daily free limit for voice synthesis has been reached. "
                    "No paid services were used. Please try again after the quota resets."
                ),
                internal_detail=detail,
            )
        if "daily_quota_exhausted" in codes:
            raise QuotaExhaustedError(
                message=(
                    "Voice synthesis quota has been exhausted for the available free models. "
                    "No paid services were used. Please try again later."
                ),
                internal_detail=detail,
            )
        if had_rate_limited or codes == {"rate_limited"}:
            raise AllProvidersFailedError(
                message=(
                    "Voice synthesis is temporarily busy due to rate limits. "
                    "Please try again shortly."
                ),
                internal_detail=detail,
            )
        if "provider_auth_error" in codes and codes <= {"provider_auth_error"}:
            raise ProviderError(
                message="Voice synthesis could not authenticate with the AI provider. Please verify your API key.",
                status_code=503,
                error_code="provider_auth_error",
                internal_detail=detail,
                retryable=False,
            )
        if codes == {"provider_timeout"}:
            raise ProviderTimeoutError(internal_detail=detail)
        if codes == {"unsupported_model"}:
            raise ProviderError(
                message="The configured voice synthesis model is not supported by the provider.",
                status_code=503,
                error_code="unsupported_model",
                internal_detail=detail,
                retryable=False,
            )
        if codes <= {"empty_audio", "invalid_audio"} and codes:
            raise ProviderError(
                message="The voice synthesis provider returned empty or invalid audio. Please try again.",
                status_code=502,
                error_code="invalid_audio",
                internal_detail=detail,
                retryable=False,
            )
        if "provider_billing_required" in codes and codes <= {"provider_billing_required"}:
            raise ProviderError(
                message="Voice synthesis requires account billing on the configured provider. No paid services were used.",
                status_code=503,
                error_code="provider_billing_required",
                internal_detail=detail,
                retryable=False,
            )
        raise AllProvidersFailedError(
            message="Voice synthesis failed because no eligible TTS service could generate audio. Please try again shortly.",
            internal_detail=detail,
        )

    async def route_tts(
        self,
        db: Session,
        text: str,
        voice: Optional[str] = None,
        user_id: Optional[str] = None,
        language: Optional[str] = None,
    ) -> tuple[bytes, str]:
        from app.security.file_validation import validate_audio_bytes

        # Strictly select TTS-capable models only (never fall back to chat models).
        eligible, had_configured, had_quota_exhausted, had_rate_limited = self._select_eligible(db, "tts", user_id=user_id)
        if not eligible:
            if had_quota_exhausted:
                raise QuotaExhaustedError(
                    message=(
                        "The daily free limit for voice synthesis has been reached. "
                        "No paid services were used. Please try again after the quota resets."
                    ),
                    internal_detail="All configured free-tier TTS quotas exhausted or on daily cooldown.",
                )
            if had_rate_limited:
                raise AllProvidersFailedError(
                    message="Voice synthesis is temporarily busy due to rate limits. Please try again shortly.",
                    internal_detail="All configured TTS providers are on rate-limit cooldown.",
                )
            raise ConfigurationError(
                message="No text-to-speech model is currently enabled or configured. Please check API Keys settings.",
                internal_detail="No configured hosted provider available for capability=tts.",
            )

        failures: list[tuple[str, str, Exception]] = []
        for idx, cfg in enumerate(eligible):
            provider = self.registry.get(cfg.provider)
            if provider is None:
                continue
            if get_active_cooldown(cfg.provider, cfg.model_id) is not None:
                continue
            t0 = time.perf_counter()
            try:
                with use_api_key_user(user_id):
                    audio_bytes, mime_type = await provider.synthesize_speech(
                        text=text,
                        model_id=cfg.model_id,
                        timeout_seconds=cfg.timeout_seconds,
                        voice_name=voice,
                        language=language,
                    )
                if not validate_audio_bytes(audio_bytes, mime_type):
                    raise ProviderError(
                        error_code="invalid_audio",
                        internal_detail=f"TTS {cfg.provider}/{cfg.model_id} returned invalid audio payload.",
                        retryable=False,
                    )
                latency_ms = int((time.perf_counter() - t0) * 1000)
                mark_dynamic_key_used(db, cfg.provider, user_id=user_id)
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="tts",
                    tier=cfg.tier,
                    user_id=user_id,
                    latency_ms=latency_ms,
                    success=True,
                    was_fallback=idx > 0,
                )
                return audio_bytes, mime_type
            except (ProviderError, ConfigurationError) as exc:
                failures.append((cfg.provider, cfg.model_id, exc))
                if isinstance(exc, ProviderRateLimitError):
                    mark_cooldown(
                        cfg.provider,
                        cfg.model_id,
                        exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
                        is_daily_quota=exc.is_daily_quota,
                        scope_provider=exc.scope_provider,
                    )
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="tts",
                    tier=cfg.tier,
                    user_id=user_id,
                    success=False,
                    error_code=exc.error_code,
                    was_fallback=idx > 0,
                )
                logger.warning(f"TTS failover [{cfg.provider}/{cfg.model_id}]: {exc.internal_detail}")
        self._raise_tts_failure(
            failures,
            had_quota_exhausted=had_quota_exhausted,
            had_rate_limited=had_rate_limited,
        )

    async def route_stt(
        self,
        db: Session,
        audio_bytes: bytes,
        mime_type: str,
        user_id: Optional[str] = None,
        language: Optional[str] = None,
    ) -> ProviderChatResponse:
        eligible, had_configured, had_quota_exhausted, had_rate_limited = self._select_eligible(db, "stt", user_id=user_id)
        if not eligible:
            self._raise_if_none("stt", had_configured, had_quota_exhausted, had_rate_limited)

        last_error: Optional[Exception] = None
        for idx, cfg in enumerate(eligible):
            provider = self.registry.get(cfg.provider)
            if provider is None:
                continue
            if get_active_cooldown(cfg.provider, cfg.model_id) is not None:
                continue
            try:
                with use_api_key_user(user_id):
                    res = await provider.transcribe_audio(
                        audio_bytes=audio_bytes,
                        mime_type=mime_type,
                        model_id=cfg.model_id,
                        timeout_seconds=cfg.timeout_seconds,
                        language=language,
                    )
                mark_dynamic_key_used(db, cfg.provider, user_id=user_id)
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="stt",
                    tier=cfg.tier,
                    user_id=user_id,
                    latency_ms=res.latency_ms,
                    success=True,
                    was_fallback=idx > 0,
                )
                return res
            except ProviderError as exc:
                last_error = exc
                if isinstance(exc, ProviderRateLimitError):
                    mark_cooldown(
                        cfg.provider,
                        cfg.model_id,
                        exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
                        is_daily_quota=exc.is_daily_quota,
                        scope_provider=exc.scope_provider,
                    )
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="stt",
                    tier=cfg.tier,
                    user_id=user_id,
                    success=False,
                    error_code=exc.error_code,
                    was_fallback=idx > 0,
                )
        raise AllProvidersFailedError(internal_detail=f"Speech transcription failed: {last_error}")

    async def route_embeddings(
        self,
        db: Session,
        texts: list[str],
        user_id: Optional[str] = None,
    ) -> ProviderEmbeddingResponse:
        eligible, had_configured, had_quota_exhausted, had_rate_limited = self._select_eligible(db, "embedding", user_id=user_id)
        if not eligible:
            self._raise_if_none("embedding", had_configured, had_quota_exhausted, had_rate_limited)

        last_error: Optional[Exception] = None
        for idx, cfg in enumerate(eligible):
            provider = self.registry.get(cfg.provider)
            if provider is None:
                continue
            if get_active_cooldown(cfg.provider, cfg.model_id) is not None:
                continue
            try:
                with use_api_key_user(user_id):
                    res = await provider.create_embeddings(
                        texts=texts,
                        model_id=cfg.model_id,
                        timeout_seconds=cfg.timeout_seconds,
                    )
                mark_dynamic_key_used(db, cfg.provider, user_id=user_id)
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="embedding",
                    tier=cfg.tier,
                    user_id=user_id,
                    latency_ms=res.latency_ms,
                    success=True,
                    was_fallback=idx > 0,
                )
                return res
            except ProviderError as exc:
                last_error = exc
                if isinstance(exc, ProviderRateLimitError):
                    mark_cooldown(
                        cfg.provider,
                        cfg.model_id,
                        exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
                        is_daily_quota=exc.is_daily_quota,
                        scope_provider=exc.scope_provider,
                    )
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="embedding",
                    tier=cfg.tier,
                    user_id=user_id,
                    success=False,
                    error_code=exc.error_code,
                    was_fallback=idx > 0,
                )
        raise AllProvidersFailedError(internal_detail=f"Embeddings failed: {last_error}")

    async def route_rerank(
        self,
        db: Session,
        query: str,
        documents: list[str],
        top_n: int = 5,
        user_id: Optional[str] = None,
    ) -> ProviderRerankResponse:
        eligible, had_configured, had_quota_exhausted, had_rate_limited = self._select_eligible(db, "rerank", user_id=user_id)
        if not eligible:
            self._raise_if_none("rerank", had_configured, had_quota_exhausted, had_rate_limited)

        last_error: Optional[Exception] = None
        for idx, cfg in enumerate(eligible):
            provider = self.registry.get(cfg.provider)
            if provider is None:
                continue
            if get_active_cooldown(cfg.provider, cfg.model_id) is not None:
                continue
            try:
                with use_api_key_user(user_id):
                    res = await provider.rerank(
                        query=query,
                        documents=documents,
                        model_id=cfg.model_id,
                        top_n=top_n,
                        timeout_seconds=cfg.timeout_seconds,
                    )
                mark_dynamic_key_used(db, cfg.provider, user_id=user_id)
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="rerank",
                    tier=cfg.tier,
                    user_id=user_id,
                    latency_ms=res.latency_ms,
                    success=True,
                    was_fallback=idx > 0,
                )
                return res
            except ProviderError as exc:
                last_error = exc
                if isinstance(exc, ProviderRateLimitError):
                    mark_cooldown(
                        cfg.provider,
                        cfg.model_id,
                        exc.reset_after_seconds or (3600.0 if exc.is_daily_quota else 60.0),
                        is_daily_quota=exc.is_daily_quota,
                        scope_provider=exc.scope_provider,
                    )
                self.tracker.record(
                    db,
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    capability="rerank",
                    tier=cfg.tier,
                    user_id=user_id,
                    success=False,
                    error_code=exc.error_code,
                    was_fallback=idx > 0,
                )
        raise AllProvidersFailedError(internal_detail=f"Rerank failed: {last_error}")


omni_router = OmniRouter()
