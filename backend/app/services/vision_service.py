import base64
from typing import Optional
from sqlalchemy.orm import Session
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import FileRecord
from app.integrations.base import ChatMessage
from app.router.omni_router import OmniRouter, omni_router
from app.security.file_validation import resolve_user_storage_path


class VisionService:
    """Analyzes uploaded images using hosted multimodal vision models."""

    def __init__(self, router: Optional[OmniRouter] = None) -> None:
        self.router = router or omni_router

    async def analyze_image(
        self,
        db: Session,
        user_id: str,
        file_id: str,
        prompt: str = "Describe this image clearly and accurately.",
    ) -> str:
        record = (
            db.query(FileRecord)
            .filter(FileRecord.id == file_id, FileRecord.user_id == user_id)
            .first()
        )
        if not record:
            raise NotFoundError("Image file not found.")
        if not record.mime_type.startswith("image/"):
            raise ValidationError("The selected file is not an image.")

        path = resolve_user_storage_path(user_id, record.stored_name)
        if not path.exists():
            raise NotFoundError("Stored image file is missing.")

        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        messages = [
            ChatMessage(
                role="user",
                content=prompt,
                image_base64=encoded,
                image_mime=record.mime_type,
            )
        ]
        response = await self.router.route_chat(
            db=db,
            messages=messages,
            capability="vision",
            user_id=user_id,
        )
        return response.content


vision_service = VisionService()
