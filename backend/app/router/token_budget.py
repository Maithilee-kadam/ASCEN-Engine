import math
import threading
import uuid
from dataclasses import dataclass
from typing import Callable, Optional, Sequence, TypeVar
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import BudgetExceededError
from app.integrations.base import ChatMessage
from app.router.quota import QuotaTracker, quota_tracker, today_utc_str

_T = TypeVar("_T")


def compute_accounting_total(
    tokens_in: Optional[int] = None,
    tokens_out: Optional[int] = None,
    tokens_thinking: Optional[int] = None,
    tokens_cached: Optional[int] = None,
    total_tokens: Optional[int] = None,
) -> int:
    """Single source of truth for token budget accounting.

    Rules:
    - Uses provider-reported `total_tokens` verbatim when present and non-negative.
    - Otherwise sums `tokens_in + tokens_out + tokens_thinking`.
    - Never adds `tokens_cached` on top of `tokens_in` (cached tokens are a subset
      of prompt/input tokens in Gemini and OpenAI-compatible APIs).
    - Treats missing (None) values honestly as 0 for budget math without inventing counts.
    """
    if total_tokens is not None and not isinstance(total_tokens, bool) and total_tokens >= 0:
        return int(total_tokens)
    t_in = max(int(tokens_in), 0) if (tokens_in is not None and not isinstance(tokens_in, bool)) else 0
    t_out = max(int(tokens_out), 0) if (tokens_out is not None and not isinstance(tokens_out, bool)) else 0
    t_think = (
        max(int(tokens_thinking), 0)
        if (tokens_thinking is not None and not isinstance(tokens_thinking, bool))
        else 0
    )
    return t_in + t_out + t_think


def estimate_input_tokens(
    messages: Sequence[ChatMessage],
    *,
    chars_per_token: Optional[int] = None,
) -> int:
    """Conservative preflight input-token estimate for budget reservation only.

    Never stored as actual usage in `usage_records`.
    """
    ratio = max(
        int(chars_per_token if chars_per_token is not None else get_settings().AGENT_ESTIMATED_CHARS_PER_TOKEN),
        1,
    )
    total = 0
    for msg in messages:
        content = msg.content or ""
        total += max(1, math.ceil(len(content) / ratio)) + 4
        if msg.image_base64:
            # Conservative fixed estimate for inline image payloads
            total += 258
    return max(total, 1)


@dataclass(frozen=True)
class BudgetLimits:
    max_task_tokens: int
    max_turns_per_task: int
    max_user_daily_tokens: int

    @classmethod
    def from_settings(cls) -> "BudgetLimits":
        cfg = get_settings()
        return cls(
            max_task_tokens=int(cfg.AGENT_MAX_TASK_TOKENS),
            max_turns_per_task=int(cfg.AGENT_MAX_TURNS_PER_TASK),
            max_user_daily_tokens=int(cfg.AGENT_MAX_USER_DAILY_TOKENS),
        )


@dataclass(frozen=True)
class BudgetReservation:
    reservation_id: str
    user_id: Optional[str]
    task_id: Optional[str]
    reserved_tokens: int
    reserved_turns: int
    estimated_input_tokens: int = 0
    effective_max_output_tokens: Optional[int] = None
    turn_scope: Optional[str] = None


@dataclass(frozen=True)
class BudgetSnapshot:
    user_id: Optional[str]
    task_id: Optional[str]
    task_tokens_used: int
    task_tokens_reserved: int
    task_turns_used: int
    task_turns_reserved: int
    daily_tokens_used: int
    daily_tokens_reserved: int
    limits: BudgetLimits


class TokenBudgetService:
    """Thread- and coroutine-safe token and turn budget guard.

    Prevents concurrent requests from bypassing task or daily user limits via
    atomic in-memory reservations paired with persisted `UsageRecord` totals.
    Caps `max_output_tokens` to fit within remaining task and daily budgets,
    and reconciles temporary reservations atomically with persisted usage.
    Never triggers paid fallback when a limit is reached.
    """

    def __init__(self, tracker: Optional[QuotaTracker] = None) -> None:
        self.tracker = tracker or quota_tracker
        self._lock = threading.RLock()
        self._reservations: dict[str, BudgetReservation] = {}

    def _active_totals_locked(
        self,
        *,
        user_id: Optional[str],
        task_id: Optional[str],
        turn_scope: Optional[str] = None,
    ) -> tuple[int, int, int, int]:
        task_res_tokens = 0
        task_res_turns = 0
        user_res_tokens = 0
        scope_res_turns = 0
        for res in self._reservations.values():
            if task_id and res.task_id == task_id:
                task_res_tokens += res.reserved_tokens
                task_res_turns += res.reserved_turns
                if turn_scope is not None and res.turn_scope == turn_scope:
                    scope_res_turns += res.reserved_turns
            if user_id and res.user_id == user_id:
                user_res_tokens += res.reserved_tokens
        return task_res_tokens, task_res_turns, user_res_tokens, scope_res_turns

    def get_snapshot(
        self,
        db: Session,
        *,
        user_id: Optional[str],
        task_id: Optional[str] = None,
        limits: Optional[BudgetLimits] = None,
        usage_date: Optional[str] = None,
    ) -> BudgetSnapshot:
        resolved = limits or BudgetLimits.from_settings()
        day = usage_date or today_utc_str()
        with self._lock:
            task_res_tokens, task_res_turns, user_res_tokens, _ = self._active_totals_locked(
                user_id=user_id, task_id=task_id
            )
            task_totals = (
                self.tracker.get_task_token_totals(db, user_id=user_id, task_id=task_id)
                if task_id
                else {"total_tokens": 0, "turn_count": 0}
            )
            daily_used = (
                self.tracker.get_user_daily_tokens(db, user_id=user_id, usage_date=day)
                if user_id
                else 0
            )
        return BudgetSnapshot(
            user_id=user_id,
            task_id=task_id,
            task_tokens_used=task_totals["total_tokens"],
            task_tokens_reserved=task_res_tokens,
            task_turns_used=task_totals["turn_count"],
            task_turns_reserved=task_res_turns,
            daily_tokens_used=daily_used,
            daily_tokens_reserved=user_res_tokens,
            limits=resolved,
        )

    def check_and_reserve(
        self,
        db: Session,
        *,
        user_id: Optional[str],
        task_id: Optional[str] = None,
        estimated_tokens: int = 0,
        estimated_input_tokens: Optional[int] = None,
        requested_max_output_tokens: Optional[int] = None,
        reserve_turn: bool = True,
        limits: Optional[BudgetLimits] = None,
        usage_date: Optional[str] = None,
        turn_scope: Optional[str] = None,
        turn_scope_used: int = 0,
        max_turns_per_scope: Optional[int] = None,
    ) -> BudgetReservation:
        """Atomically checks task and daily user limits, caps output tokens, and reserves capacity.

        When `estimated_input_tokens` and `requested_max_output_tokens` are supplied:
        - Rejects immediately if input estimate alone meets/exceeds remaining budget.
        - Otherwise caps `effective_max_output_tokens` to fit cleanly inside the
          tightest remaining budget (task or daily user limit).
        - Reserves `estimated_input_tokens + effective_max_output_tokens` so concurrent
          requests cannot overshoot the budget.
        """
        resolved = limits or BudgetLimits.from_settings()
        turn_inc = 1 if reserve_turn else 0
        day = usage_date or today_utc_str()
        in_est = max(int(estimated_input_tokens or 0), 0) if estimated_input_tokens is not None else 0
        req_out = max(int(requested_max_output_tokens), 1) if requested_max_output_tokens is not None else None

        with self._lock:
            task_res_tokens, task_res_turns, user_res_tokens, scope_res_turns = self._active_totals_locked(
                user_id=user_id, task_id=task_id, turn_scope=turn_scope
            )
            remaining_candidates: list[int] = []
            task_effective_used = 0
            daily_effective_used = 0

            if task_id:
                if (
                    turn_scope is not None
                    and max_turns_per_scope is not None
                    and (int(turn_scope_used) + scope_res_turns + turn_inc) > int(max_turns_per_scope)
                ):
                    used_scope = int(turn_scope_used) + scope_res_turns
                    raise BudgetExceededError(
                        message=(
                            f"Batch turn limit reached ({used_scope}/{int(max_turns_per_scope)} turns for {turn_scope}). "
                            "No paid services were used."
                        ),
                        budget_type="batch_turns",
                        limit=int(max_turns_per_scope),
                        used=used_scope,
                        internal_detail=(
                            f"batch_turns exceeded for task={task_id} scope={turn_scope} user={user_id}: "
                            f"used={turn_scope_used} reserved={scope_res_turns} limit={max_turns_per_scope}"
                        ),
                    )
                task_totals = self.tracker.get_task_token_totals(db, user_id=user_id, task_id=task_id)
                projected_turns = task_totals["turn_count"] + task_res_turns + turn_inc
                if projected_turns > resolved.max_turns_per_task:
                    raise BudgetExceededError(
                        message=(
                            f"Task turn limit reached ({task_totals['turn_count']}/{resolved.max_turns_per_task} turns). "
                            "No paid services were used."
                        ),
                        budget_type="task_turns",
                        limit=resolved.max_turns_per_task,
                        used=task_totals["turn_count"] + task_res_turns,
                        internal_detail=(
                            f"task_turns exceeded for task={task_id} user={user_id}: "
                            f"used={task_totals['turn_count']} reserved={task_res_turns} limit={resolved.max_turns_per_task}"
                        ),
                    )
                task_effective_used = task_totals["total_tokens"] + task_res_tokens
                remaining_candidates.append(resolved.max_task_tokens - task_effective_used)

            if user_id:
                daily_used = self.tracker.get_user_daily_tokens(db, user_id=user_id, usage_date=day)
                daily_effective_used = daily_used + user_res_tokens
                remaining_candidates.append(resolved.max_user_daily_tokens - daily_effective_used)

            # Determine reservation size and capped max_output_tokens
            effective_max_out = req_out
            if req_out is not None and estimated_input_tokens is not None:
                if remaining_candidates:
                    tightest_remaining = min(remaining_candidates)
                    output_headroom = tightest_remaining - in_est
                    if output_headroom <= 0:
                        if task_id and (resolved.max_task_tokens - task_effective_used) <= (
                            resolved.max_user_daily_tokens - daily_effective_used if user_id else float("inf")
                        ):
                            raise BudgetExceededError(
                                message=(
                                    f"Task token budget reached ({task_effective_used:,}/{resolved.max_task_tokens:,} tokens). "
                                    "No paid services were used."
                                ),
                                budget_type="task_tokens",
                                limit=resolved.max_task_tokens,
                                used=task_effective_used,
                                internal_detail=(
                                    f"task_tokens insufficient headroom for task={task_id} user={user_id}: "
                                    f"used={task_effective_used} in_est={in_est} limit={resolved.max_task_tokens}"
                                ),
                            )
                        raise BudgetExceededError(
                            message=(
                                f"Daily token limit reached ({daily_effective_used:,}/{resolved.max_user_daily_tokens:,} tokens today). "
                                "No paid services were used."
                            ),
                            budget_type="daily_user_tokens",
                            limit=resolved.max_user_daily_tokens,
                            used=daily_effective_used,
                            internal_detail=(
                                f"daily_user_tokens insufficient headroom for user={user_id} date={day}: "
                                f"used={daily_effective_used} in_est={in_est} limit={resolved.max_user_daily_tokens}"
                            ),
                        )
                    effective_max_out = min(req_out, output_headroom)
                reserved_total = in_est + (effective_max_out or 0)
            else:
                reserved_total = max(int(estimated_tokens or 0), 0)
                if task_id and (
                    (reserved_total > 0 and task_effective_used + reserved_total > resolved.max_task_tokens)
                    or (reserved_total == 0 and task_effective_used >= resolved.max_task_tokens)
                ):
                    raise BudgetExceededError(
                        message=(
                            f"Task token budget reached ({task_effective_used:,}/{resolved.max_task_tokens:,} tokens). "
                            "No paid services were used."
                        ),
                        budget_type="task_tokens",
                        limit=resolved.max_task_tokens,
                        used=task_effective_used,
                        internal_detail=(
                            f"task_tokens exceeded for task={task_id} user={user_id}: "
                            f"used={task_effective_used} est={reserved_total} limit={resolved.max_task_tokens}"
                        ),
                    )
                if user_id and (
                    (reserved_total > 0 and daily_effective_used + reserved_total > resolved.max_user_daily_tokens)
                    or (reserved_total == 0 and daily_effective_used >= resolved.max_user_daily_tokens)
                ):
                    raise BudgetExceededError(
                        message=(
                            f"Daily token limit reached ({daily_effective_used:,}/{resolved.max_user_daily_tokens:,} tokens today). "
                            "No paid services were used."
                        ),
                        budget_type="daily_user_tokens",
                        limit=resolved.max_user_daily_tokens,
                        used=daily_effective_used,
                        internal_detail=(
                            f"daily_user_tokens exceeded for user={user_id} date={day}: "
                            f"used={daily_effective_used} est={reserved_total} limit={resolved.max_user_daily_tokens}"
                        ),
                    )

            reservation = BudgetReservation(
                reservation_id=uuid.uuid4().hex,
                user_id=user_id,
                task_id=task_id,
                reserved_tokens=reserved_total,
                reserved_turns=turn_inc,
                estimated_input_tokens=in_est,
                effective_max_output_tokens=effective_max_out,
                turn_scope=turn_scope,
            )
            self._reservations[reservation.reservation_id] = reservation
            return reservation

    def reconcile_and_release(
        self,
        reservation: Optional[BudgetReservation],
        persist_usage_fn: Callable[[], _T],
    ) -> _T:
        """Atomically persists actual usage and releases the temporary reservation.

        Holding `self._lock` across both steps ensures concurrent callers never observe
        both the committed `UsageRecord` and the temporary reservation at once (no
        transient double-count) and never observe a gap after release (no bypass).
        """
        with self._lock:
            result = persist_usage_fn()
            if reservation is not None:
                self._reservations.pop(reservation.reservation_id, None)
            return result

    def release_reservation(self, reservation: Optional[BudgetReservation]) -> None:
        if reservation is None:
            return
        with self._lock:
            self._reservations.pop(reservation.reservation_id, None)

    def active_reservation_count(self) -> int:
        with self._lock:
            return len(self._reservations)

    def active_reserved_tokens(
        self,
        *,
        user_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> int:
        with self._lock:
            total = 0
            for res in self._reservations.values():
                if task_id is not None and res.task_id != task_id:
                    continue
                if user_id is not None and res.user_id != user_id:
                    continue
                total += res.reserved_tokens
            return total

    def clear_reservations(self) -> None:
        with self._lock:
            self._reservations.clear()


token_budget_service = TokenBudgetService()
