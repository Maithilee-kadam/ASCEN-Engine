from datetime import datetime, timezone
from typing import Optional
from sqlalchemy import func
from sqlalchemy.orm import Session
from app.database.models import UsageRecord


def today_utc_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class QuotaTracker:
    """Tracks provider/model daily free-tier usage and persists telemetry."""

    def get_daily_count(
        self,
        db: Session,
        provider: str,
        model_id: Optional[str] = None,
        usage_date: Optional[str] = None,
    ) -> int:
        day = usage_date or today_utc_str()
        query = db.query(func.count(UsageRecord.id)).filter(
            UsageRecord.provider == provider,
            UsageRecord.usage_date == day,
            UsageRecord.success.is_(True),
        )
        normalized_model_id = model_id.strip() if isinstance(model_id, str) else ""
        if normalized_model_id:
            query = query.filter(UsageRecord.model_id == normalized_model_id)
        return int(query.scalar() or 0)

    def has_quota(
        self,
        db: Session,
        provider: str,
        daily_limit: int,
        model_id: Optional[str] = None,
    ) -> bool:
        if daily_limit <= 0:
            return False
        used = self.get_daily_count(db, provider=provider, model_id=model_id)
        return used < daily_limit

    def get_user_daily_tokens(
        self,
        db: Session,
        user_id: str,
        usage_date: Optional[str] = None,
    ) -> int:
        """Returns persisted daily token consumption for a user.

        Sums tokens_in + tokens_out + tokens_thinking across successful calls.
        `tokens_cached` is intentionally NOT added on top of `tokens_in` to avoid
        double-counting cached prompt tokens.
        """
        day = usage_date or today_utc_str()
        row = (
            db.query(
                func.coalesce(func.sum(UsageRecord.tokens_in), 0),
                func.coalesce(func.sum(UsageRecord.tokens_out), 0),
                func.coalesce(func.sum(UsageRecord.tokens_thinking), 0),
            )
            .filter(
                UsageRecord.user_id == user_id,
                UsageRecord.usage_date == day,
                UsageRecord.success.is_(True),
            )
            .first()
        )
        if not row:
            return 0
        return int(row[0] or 0) + int(row[1] or 0) + int(row[2] or 0)

    def get_task_token_totals(
        self,
        db: Session,
        *,
        user_id: Optional[str],
        task_id: str,
    ) -> dict[str, int]:
        """Returns cumulative persisted token counts and successful turn count for a task."""
        q = db.query(
            func.coalesce(func.sum(UsageRecord.tokens_in), 0),
            func.coalesce(func.sum(UsageRecord.tokens_out), 0),
            func.coalesce(func.sum(UsageRecord.tokens_thinking), 0),
            func.coalesce(func.sum(UsageRecord.tokens_cached), 0),
            func.count(UsageRecord.id),
        ).filter(
            UsageRecord.task_id == task_id,
            UsageRecord.success.is_(True),
        )
        if user_id is not None:
            q = q.filter(UsageRecord.user_id == user_id)
        row = q.first()
        if not row:
            return {
                "tokens_in": 0,
                "tokens_out": 0,
                "tokens_thinking": 0,
                "tokens_cached": 0,
                "total_tokens": 0,
                "turn_count": 0,
            }
        t_in = int(row[0] or 0)
        t_out = int(row[1] or 0)
        t_think = int(row[2] or 0)
        t_cached = int(row[3] or 0)
        return {
            "tokens_in": t_in,
            "tokens_out": t_out,
            "tokens_thinking": t_think,
            "tokens_cached": t_cached,
            "total_tokens": t_in + t_out + t_think,
            "turn_count": int(row[4] or 0),
        }

    def record(
        self,
        db: Session,
        *,
        provider: str,
        model_id: str,
        capability: str,
        tier: str = "free",
        user_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        task_id: Optional[str] = None,
        tokens_in: Optional[int] = 0,
        tokens_out: Optional[int] = 0,
        tokens_thinking: Optional[int] = 0,
        tokens_cached: Optional[int] = 0,
        latency_ms: int = 0,
        success: bool = True,
        error_code: Optional[str] = None,
        was_fallback: bool = False,
    ) -> UsageRecord:
        entry = UsageRecord(
            user_id=user_id,
            conversation_id=conversation_id,
            task_id=task_id,
            provider=provider,
            model_id=model_id,
            capability=capability,
            tier=tier,
            usage_date=today_utc_str(),
            tokens_in=int(tokens_in) if tokens_in is not None else 0,
            tokens_out=int(tokens_out) if tokens_out is not None else 0,
            tokens_thinking=int(tokens_thinking) if tokens_thinking is not None else 0,
            tokens_cached=int(tokens_cached) if tokens_cached is not None else 0,
            latency_ms=int(latency_ms) if latency_ms is not None else 0,
            success=success,
            error_code=error_code,
            was_fallback=was_fallback,
        )
        db.add(entry)
        db.commit()
        db.refresh(entry)
        return entry


quota_tracker = QuotaTracker()
