import time
from typing import Any, Optional
import httpx
from app.core.config import get_settings
from app.security.api_keys import get_effective_api_key, get_provider_base_url

# In-memory cache of VERIFIED model context-window limits fetched directly from provider APIs.
# Format: {(provider, model_id): (context_limit_or_none, expires_at_epoch)}
_CONTEXT_LIMIT_CACHE: dict[tuple[str, str], tuple[Optional[int], float]] = {}
_CACHE_TTL_SECONDS = 12 * 3600.0


def set_cached_context_limit(provider: str, model_id: str, limit: Optional[int]) -> None:
    """Stores a verified context-window limit (or None when unavailable) in cache."""
    _CONTEXT_LIMIT_CACHE[(provider, model_id)] = (limit, time.time() + _CACHE_TTL_SECONDS)


def clear_context_limit_cache() -> None:
    _CONTEXT_LIMIT_CACHE.clear()


async def fetch_verified_context_limit(
    provider: str,
    model_id: str,
    user_id: Optional[str] = None,
) -> Optional[int]:
    """Queries the provider's official model metadata API for the verified context window.

    Returns None when unavailable — never invents or guesses a context-window limit.
    """
    if not provider or not model_id:
        return None
    cache_key = (provider, model_id)
    now = time.time()
    cached = _CONTEXT_LIMIT_CACHE.get(cache_key)
    if cached and cached[1] > now:
        return cached[0]

    api_key = get_effective_api_key(provider, user_id=user_id)
    if not api_key:
        return None

    limit: Optional[int] = None
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            if provider == "gemini":
                base = (get_provider_base_url("gemini") or settings.GEMINI_BASE_URL).rstrip("/")
                r = await client.get(f"{base}/models/{model_id}", params={"key": api_key})
                if r.status_code == 200:
                    val = r.json().get("inputTokenLimit")
                    if isinstance(val, int) and val > 0:
                        limit = val
            elif provider == "cohere":
                base = (get_provider_base_url("cohere") or settings.COHERE_BASE_URL).rstrip("/")
                v1_base = base[:-3] + "/v1" if base.endswith("/v2") else base
                r = await client.get(
                    f"{v1_base}/models/{model_id}",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                if r.status_code == 200:
                    val = r.json().get("context_length")
                    if isinstance(val, int) and val > 0:
                        limit = val
            elif provider == "openrouter":
                base = (get_provider_base_url("openrouter") or settings.OPENROUTER_BASE_URL).rstrip("/")
                r = await client.get(
                    f"{base}/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                if r.status_code == 200:
                    for item in (r.json().get("data") or []):
                        if isinstance(item, dict) and item.get("id") == model_id:
                            val = item.get("context_length")
                            if isinstance(val, int) and val > 0:
                                limit = val
                            break
    except Exception:
        limit = None

    set_cached_context_limit(provider, model_id, limit)
    return limit


def compute_token_status(
    *,
    provider: Optional[str],
    model_id: Optional[str],
    input_tokens: Optional[int],
    output_tokens: Optional[int],
    total_tokens: Optional[int],
    context_limit: Optional[int],
    latency_ms: Optional[int],
    status: str,
    failover_history: Optional[list[dict[str, Any]]] = None,
    usage_source: str = "unavailable",
) -> dict[str, Any]:
    """Builds a strictly factual AI status snapshot.

    Rules:
    - Uses provider-reported prompt/completion/total tokens verbatim when available.
    - Calculates total_tokens ONLY when absent and BOTH input_tokens & output_tokens are reported.
    - Calculates remaining_context_tokens & context_usage_percent ONLY when a verified
      context_limit AND actual context consumed (input_tokens or total_tokens) are known.
    - Never fabricates values or confuses API daily quota with context tokens.
    """
    resolved_total: Optional[int] = total_tokens
    total_calculated = False
    if resolved_total is None and input_tokens is not None and output_tokens is not None:
        resolved_total = int(input_tokens) + int(output_tokens)
        total_calculated = True

    context_consumed: Optional[int] = None
    if input_tokens is not None:
        context_consumed = int(input_tokens)
    elif resolved_total is not None:
        context_consumed = int(resolved_total)

    remaining_context: Optional[int] = None
    usage_pct: Optional[float] = None
    if isinstance(context_limit, int) and context_limit > 0 and context_consumed is not None:
        remaining_context = max(context_limit - context_consumed, 0)
        usage_pct = round(min((context_consumed / context_limit) * 100.0, 100.0), 4)

    return {
        "provider": provider,
        "model_id": model_id,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "used_tokens": resolved_total,
        "total_tokens": resolved_total,
        "total_tokens_calculated": total_calculated,
        "current_context_usage": context_consumed,
        "context_limit": context_limit,
        "remaining_context_tokens": remaining_context,
        "context_usage_percent": usage_pct,
        "latency_ms": latency_ms,
        "status": status,  # active | failed | idle | unavailable
        "usage_source": usage_source,  # provider_reported | partial | empty | unavailable
        "failover_history": list(failover_history or []),
    }


def empty_conversation_status(conversation_id: Optional[str] = None) -> dict[str, Any]:
    """Returns a clean zeroed status for a conversation with no successful model response."""
    return {
        "conversation_id": conversation_id,
        "provider": None,
        "model_id": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "used_tokens": 0,
        "total_tokens": 0,
        "total_tokens_calculated": False,
        "current_context_usage": 0,
        "context_limit": None,
        "remaining_context_tokens": None,
        "context_usage_percent": None,
        "latency_ms": None,
        "status": "idle",
        "usage_source": "empty",
        "failover_history": [],
        "daily_tokens_used": None,
        "daily_tokens_limit": None,
    }


_LLM_CAPABILITIES = ("chat", "code", "reasoning", "vision")


async def compute_conversation_token_status(
    db: Any,
    user_id: str,
    conversation_id: str,
) -> dict[str, Any]:
    """Computes strictly conversation-scoped cumulative token usage and current context window.

    Guarantees:
    - Never reads UsageRecord rows from another conversation or global latest records.
    - Deduplicates every UsageRecord and legacy parent Task snapshot so nothing is double-counted.
    - total_tokens = cumulative input_tokens + cumulative output_tokens across this conversation.
    - remaining_context_tokens = verified_context_limit - current_context_usage (latest turn),
      never confusing cumulative history tokens with the active model's context window.
    - New conversations with no successful model response return used_tokens=0, total_tokens=0,
      model_id=None, and remaining_context_tokens=None.
    """
    from app.database.models import Task, UsageRecord

    all_tasks = (
        db.query(Task)
        .filter(Task.conversation_id == conversation_id, Task.user_id == user_id)
        .order_by(Task.created_at.asc())
        .all()
    )
    parent_tasks = [t for t in all_tasks if t.parent_task_id is None]
    child_to_parent: dict[str, str] = {
        t.id: t.parent_task_id for t in all_tasks if t.parent_task_id
    }

    # Strictly scoped to this conversation_id only — NEVER global!
    usage_rows = (
        db.query(UsageRecord)
        .filter(
            UsageRecord.conversation_id == conversation_id,
            UsageRecord.user_id == user_id,
            UsageRecord.success.is_(True),
            UsageRecord.capability.in_(_LLM_CAPABILITIES),
        )
        .order_by(UsageRecord.created_at.asc())
        .all()
    )

    seen_usage_ids: set[str] = set()
    parent_ids_with_usage: set[str] = set()
    deduped_usage: list[UsageRecord] = []

    for row in usage_rows:
        if row.id in seen_usage_ids:
            continue
        seen_usage_ids.add(row.id)
        deduped_usage.append(row)
        if row.task_id:
            parent_ids_with_usage.add(child_to_parent.get(row.task_id, row.task_id))

    cum_input = 0
    cum_output = 0
    partial_total = 0
    has_reported_usage = False
    has_any_success_turn = False
    has_io_pair = False

    active_provider: Optional[str] = None
    active_model_id: Optional[str] = None
    active_latency_ms: Optional[int] = None
    latest_context_consumed: Optional[int] = None
    latest_failover_history: list[dict[str, Any]] = []
    latest_status_flag: str = "idle"
    latest_success_ts: float = -1.0

    # 1. Include deduplicated UsageRecord rows belonging directly to this conversation
    for row in deduped_usage:
        has_any_success_turn = True
        in_tok = row.tokens_in if (row.tokens_in or 0) > 0 else None
        out_tok = row.tokens_out if (row.tokens_out or 0) > 0 else None
        row_has_usage = in_tok is not None or out_tok is not None
        if row_has_usage:
            has_reported_usage = True
            if in_tok is not None and out_tok is not None:
                cum_input += int(in_tok)
                cum_output += int(out_tok)
                has_io_pair = True
            else:
                partial_total += int(in_tok or 0) + int(out_tok or 0)

        row_ts = row.created_at.timestamp() if row.created_at else 0.0
        if row_ts >= latest_success_ts:
            latest_success_ts = row_ts
            active_provider = row.provider
            active_model_id = row.model_id
            active_latency_ms = row.latency_ms
            if in_tok is not None:
                latest_context_consumed = int(in_tok)
            elif out_tok is not None:
                latest_context_consumed = int(out_tok)
            else:
                latest_context_consumed = None

    # 2. Include legacy parent tasks (pre-migration) ONLY if they have NO linked UsageRecord
    #    so nothing is ever double-counted!
    seen_task_ids: set[str] = set()
    for task in parent_tasks:
        if task.id in seen_task_ids:
            continue
        seen_task_ids.add(task.id)
        cp = task.checkpoint_json if isinstance(task.checkpoint_json, dict) else {}
        ms = cp.get("model_status") if isinstance(cp.get("model_status"), dict) else None

        # Always keep the latest failover history from the most recent task in this conversation
        if ms and isinstance(ms.get("failover_history"), list):
            latest_failover_history = list(ms["failover_history"])

        if not ms:
            continue
        ms_status = ms.get("status")
        if ms_status == "failed":
            if not has_any_success_turn:
                latest_status_flag = "failed"
            continue
        if ms_status != "active" or not ms.get("model_id"):
            continue

        task_ts = task.created_at.timestamp() if task.created_at else 0.0
        if task_ts >= latest_success_ts:
            # Prefer per-turn latency / model metadata if this task is at least as recent
            active_provider = ms.get("provider") or active_provider
            active_model_id = ms.get("model_id") or active_model_id
            if ms.get("latency_ms") is not None:
                active_latency_ms = ms.get("latency_ms")
            if ms.get("current_context_usage") is not None:
                latest_context_consumed = int(ms["current_context_usage"])
            elif ms.get("input_tokens") is not None:
                latest_context_consumed = int(ms["input_tokens"])
            elif ms.get("total_tokens") is not None and task.id not in parent_ids_with_usage:
                latest_context_consumed = int(ms["total_tokens"])
            latest_success_ts = task_ts

        if task.id in parent_ids_with_usage:
            # Already counted via UsageRecord — skip token addition to prevent double counting!
            continue

        has_any_success_turn = True
        in_tok = ms.get("input_tokens")
        out_tok = ms.get("output_tokens")
        tot_tok = ms.get("total_tokens")
        # Treat (0, 0) from legacy records with no usage_source as unavailable
        if in_tok == 0 and out_tok == 0 and not tot_tok:
            in_tok = None
            out_tok = None
        if in_tok is not None and out_tok is not None:
            cum_input += int(in_tok)
            cum_output += int(out_tok)
            has_reported_usage = True
            has_io_pair = True
        elif tot_tok is not None:
            partial_total += int(tot_tok)
            has_reported_usage = True

    if not has_any_success_turn:
        empty = empty_conversation_status(conversation_id)
        if latest_status_flag == "failed":
            empty["status"] = "failed"
            empty["failover_history"] = latest_failover_history
        return empty

    resolved_total: Optional[int]
    resolved_in: Optional[int]
    resolved_out: Optional[int]
    usage_source: str
    if has_reported_usage:
        resolved_in = cum_input if has_io_pair else None
        resolved_out = cum_output if has_io_pair else None
        resolved_total = (cum_input + cum_output + partial_total) if has_io_pair else partial_total
        usage_source = "provider_reported" if (has_io_pair and partial_total == 0) else "partial"
    else:
        resolved_in = None
        resolved_out = None
        resolved_total = None
        usage_source = "unavailable"

    context_limit = (
        await fetch_verified_context_limit(active_provider, active_model_id, user_id=user_id)
        if (active_provider and active_model_id)
        else None
    )

    remaining_context: Optional[int] = None
    usage_pct: Optional[float] = None
    if isinstance(context_limit, int) and context_limit > 0 and latest_context_consumed is not None:
        remaining_context = max(context_limit - latest_context_consumed, 0)
        usage_pct = round(min((latest_context_consumed / context_limit) * 100.0, 100.0), 4)

    from app.router.quota import quota_tracker

    daily_used = quota_tracker.get_user_daily_tokens(db, user_id)
    daily_limit = int(get_settings().AGENT_MAX_USER_DAILY_TOKENS)

    return {
        "conversation_id": conversation_id,
        "provider": active_provider,
        "model_id": active_model_id,
        "input_tokens": resolved_in,
        "output_tokens": resolved_out,
        "used_tokens": resolved_total,
        "total_tokens": resolved_total,
        "total_tokens_calculated": has_io_pair,
        "current_context_usage": latest_context_consumed,
        "context_limit": context_limit,
        "remaining_context_tokens": remaining_context,
        "context_usage_percent": usage_pct,
        "latency_ms": active_latency_ms,
        "status": "active",
        "usage_source": usage_source,
        "failover_history": latest_failover_history,
        "daily_tokens_used": daily_used,
        "daily_tokens_limit": daily_limit,
    }


async def enrich_model_configs_with_usage(
    db: Any,
    user_id: str,
    models: list[Any],
    conversation_id: Optional[str] = None,
) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]], Optional[str]]:
    """Enriches Dynamic Model Routing rows with verified context limits, per-model
    conversation-scoped token usage, remaining capacity, and active model flag.

    Guarantees:
    - Never highlights a model solely because it has priority 1.
    - Never counts failed requests as generated-response usage.
    - Never mixes or leaks token usage across conversations or users.
    - Never invents context limits or token counts (returns None when unavailable).
    """
    import asyncio
    from app.database.models import Conversation, UsageRecord

    valid_conv_id: Optional[str] = None
    if conversation_id:
        owned = (
            db.query(Conversation.id)
            .filter(Conversation.id == conversation_id, Conversation.user_id == user_id)
            .first()
        )
        if owned:
            valid_conv_id = owned[0]

    # Collect per-(provider, model_id) token consumption strictly for THIS conversation
    usage_by_model: dict[tuple[str, str], dict[str, Any]] = {}
    active_model: Optional[dict[str, Any]] = None

    if valid_conv_id:
        rows = (
            db.query(UsageRecord)
            .filter(
                UsageRecord.user_id == user_id,
                UsageRecord.conversation_id == valid_conv_id,
                UsageRecord.success.is_(True),
                UsageRecord.capability.in_(_LLM_CAPABILITIES),
            )
            .order_by(UsageRecord.created_at.asc())
            .all()
        )
        seen_ids: set[str] = set()
        for row in rows:
            if row.id in seen_ids:
                continue
            seen_ids.add(row.id)
            key = (row.provider, row.model_id)
            bucket = usage_by_model.setdefault(
                key, {"tokens": 0, "has_reported": False, "has_success": False}
            )
            bucket["has_success"] = True
            in_tok = int(row.tokens_in) if (row.tokens_in or 0) > 0 else None
            out_tok = int(row.tokens_out) if (row.tokens_out or 0) > 0 else None
            if in_tok is not None or out_tok is not None:
                bucket["tokens"] += (in_tok or 0) + (out_tok or 0)
                bucket["has_reported"] = True
            active_model = {
                "provider": row.provider,
                "model_id": row.model_id,
                "capability": row.capability,
                "conversation_id": valid_conv_id,
            }

    # Fetch verified context limits concurrently ONLY for LLM-text/vision models (deduped)
    llm_pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for m in models:
        if m.capability in _LLM_CAPABILITIES:
            pair = (m.provider, m.model_id)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                llm_pairs.append(pair)

    limits_map: dict[tuple[str, str], Optional[int]] = {}
    if llm_pairs:
        results = await asyncio.gather(
            *(fetch_verified_context_limit(p, mid, user_id=user_id) for p, mid in llm_pairs),
            return_exceptions=True,
        )
        for pair, val in zip(llm_pairs, results):
            limits_map[pair] = val if isinstance(val, int) and val > 0 else None

    # Determine whether an exact (provider, model_id, capability) row exists for active_model
    has_exact_active_row = False
    if active_model:
        has_exact_active_row = any(
            m.provider == active_model["provider"]
            and m.model_id == active_model["model_id"]
            and m.capability == active_model["capability"]
            for m in models
        )

    # Fetch today's latest real UsageRecord per (provider, model_id, capability) for availability checks
    from app.integrations.registry import provider_registry
    from app.router.omni_router import get_active_cooldown
    from app.router.quota import quota_tracker, today_utc_str
    from app.security.api_keys import (
        get_effective_key_source,
        is_capability_allowed_for_provider,
        is_provider_enabled,
    )

    today = today_utc_str()
    today_rows = (
        db.query(UsageRecord)
        .filter(UsageRecord.usage_date == today)
        .order_by(UsageRecord.created_at.desc())
        .all()
    )
    latest_by_route: dict[tuple[str, str, str], Any] = {}
    latest_by_provider_daily: dict[str, Any] = {}
    for tr in today_rows:
        rkey = (tr.provider, tr.model_id, tr.capability)
        if rkey not in latest_by_route:
            latest_by_route[rkey] = tr
        if tr.provider not in latest_by_provider_daily and (
            tr.success or tr.error_code == "daily_quota_exhausted"
        ):
            # Only track provider-level daily exhaustion if a free-models-per-day style cooldown exists
            if tr.success or (tr.error_code == "daily_quota_exhausted" and tr.provider == "openrouter"):
                latest_by_provider_daily[tr.provider] = tr

    enriched: list[dict[str, Any]] = []
    for m in models:
        is_llm = m.capability in _LLM_CAPABILITIES
        pair = (m.provider, m.model_id)
        ctx_limit = limits_map.get(pair) if is_llm else None

        used_tokens: Optional[int] = None
        remaining_tokens: Optional[int] = None
        usage_percent: Optional[float] = None
        usage_source = "unavailable" if not is_llm else "empty"

        if is_llm:
            bucket = usage_by_model.get(pair)
            if not valid_conv_id or bucket is None:
                # New Chat or model not yet used in this conversation -> strictly 0 used!
                used_tokens = 0
                usage_source = "empty"
            elif bucket["has_reported"]:
                used_tokens = int(bucket["tokens"])
                usage_source = "provider_reported"
            else:
                # Model responded without returning token counts -> stay honest!
                used_tokens = None
                usage_source = "unavailable"

            if isinstance(ctx_limit, int) and ctx_limit > 0 and isinstance(used_tokens, int):
                remaining_tokens = max(ctx_limit - used_tokens, 0)
                usage_percent = round(min((used_tokens / ctx_limit) * 100.0, 100.0), 4)

        is_active = False
        if active_model and is_llm:
            if has_exact_active_row:
                is_active = (
                    m.provider == active_model["provider"]
                    and m.model_id == active_model["model_id"]
                    and m.capability == active_model["capability"]
                )
            else:
                is_active = (
                    m.provider == active_model["provider"]
                    and m.model_id == active_model["model_id"]
                )

        # Compute genuine colour-coded availability status (never hardcoded)
        avail_status = "unknown"
        avail_reason: Optional[str] = None
        cooldown_rem: Optional[int] = None

        try:
            if is_active:
                avail_status = "using"
                avail_reason = "Currently Using"
            elif not m.is_enabled:
                avail_status = "unavailable"
                avail_reason = "Disabled"
            elif not is_provider_enabled(m.provider):
                avail_status = "unavailable"
                avail_reason = "Provider disabled"
            else:
                prov_adapter = provider_registry.get(m.provider)
                key_source = get_effective_key_source(m.provider, user_id=user_id)
                from app.security.api_keys import use_api_key_user

                with use_api_key_user(user_id):
                    adapter_configured = prov_adapter.is_configured() if prov_adapter is not None else False
                if prov_adapter is None:
                    avail_status = "unknown"
                    avail_reason = "Availability unknown"
                elif not adapter_configured:
                    avail_status = "unavailable"
                    avail_reason = "Missing API key"
                elif key_source != "none" and not is_capability_allowed_for_provider(
                    m.provider, m.capability, user_id=user_id
                ):
                    avail_status = "unavailable"
                    avail_reason = "Capability not permitted"
                else:
                    cd = get_active_cooldown(m.provider, m.model_id)
                    if cd is not None:
                        rem_sec, cd_reason = cd
                        cooldown_rem = max(int(rem_sec), 1)
                        avail_status = "unavailable"
                        avail_reason = (
                            "Daily quota exhausted"
                            if cd_reason == "daily_quota"
                            else "Rate limit cooldown"
                        )
                    elif not quota_tracker.has_quota(
                        db,
                        m.provider,
                        m.daily_limit,
                        model_id=m.model_id,
                    ):
                        avail_status = "unavailable"
                        avail_reason = "Daily quota exhausted"
                    else:
                        latest_rec = latest_by_route.get((m.provider, m.model_id, m.capability))
                        prov_daily_rec = latest_by_provider_daily.get(m.provider)
                        if latest_rec is not None and not latest_rec.success:
                            err_map = {
                                "provider_auth_error": "Invalid API key",
                                "provider_billing_required": "Billing limit reached",
                                "unsupported_model": "Model unavailable",
                                "daily_quota_exhausted": "Daily quota exhausted",
                            }
                            if latest_rec.error_code in err_map:
                                avail_status = "unavailable"
                                avail_reason = err_map[latest_rec.error_code]
                            else:
                                avail_status = "ready"
                                avail_reason = "Ready"
                        elif (
                            prov_daily_rec is not None
                            and not prov_daily_rec.success
                            and prov_daily_rec.error_code == "daily_quota_exhausted"
                        ):
                            avail_status = "unavailable"
                            avail_reason = "Daily quota exhausted"
                        else:
                            avail_status = "ready"
                            avail_reason = "Ready"
        except Exception:
            avail_status = "unknown"
            avail_reason = "Availability unknown"

        enriched.append(
            {
                "id": m.id,
                "provider": m.provider,
                "model_id": m.model_id,
                "capability": m.capability,
                "tier": m.tier,
                "priority": m.priority,
                "daily_limit": m.daily_limit,
                "timeout_seconds": m.timeout_seconds,
                "is_enabled": m.is_enabled,
                "context_limit": ctx_limit,
                "used_tokens": used_tokens,
                "remaining_tokens": remaining_tokens,
                "usage_percent": usage_percent,
                "usage_source": usage_source,
                "is_currently_using": is_active,
                "availability_status": avail_status,
                "availability_reason": avail_reason,
                "cooldown_remaining_seconds": cooldown_rem,
            }
        )

    return enriched, active_model, valid_conv_id
