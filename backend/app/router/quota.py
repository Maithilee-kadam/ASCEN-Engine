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
        if model_id:
            query = query.filter(UsageRecord.model_id == model_id)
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
        tokens_in: int = 0,
        tokens_out: int = 0,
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
