from fastapi import APIRouter, Depends
from app.core.config import get_settings
from app.database.models import User
from app.security.api_keys import has_any_configured_capability
from app.security.dependencies import get_current_user

router = APIRouter(prefix="/settings", tags=["Settings"])


@router.get("/status")
def get_workspace_status(current_user: User = Depends(get_current_user)):
    """Returns safe workspace status without exposing model names, providers, or keys."""
    settings = get_settings()
    return {
        "service_ready": has_any_configured_capability("chat", user_id=current_user.id),
        "max_upload_size_mb": settings.MAX_UPLOAD_SIZE_MB,
        "voice_input_available": has_any_configured_capability("stt", user_id=current_user.id),
        "voice_output_available": has_any_configured_capability("tts", user_id=current_user.id),
        "image_generation_available": has_any_configured_capability("image_generation", user_id=current_user.id),
        "preferences": current_user.preferences or {},
    }
