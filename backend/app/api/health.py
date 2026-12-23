from datetime import datetime, timezone
from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.database.session import get_db
from app.security.api_keys import has_any_configured_capability

router = APIRouter(tags=["Health"])


@router.get("/health")
def health_check(db: Session = Depends(get_db)):
    settings = get_settings()
    db_ok = True
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        db_ok = False

    return {
        "status": "ok" if db_ok else "degraded",
        "service": settings.APP_NAME,
        "database": "connected" if db_ok else "unavailable",
        "ai_configured": has_any_configured_capability("chat", include_any_user_presence=True),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
