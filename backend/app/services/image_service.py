from typing import Any, Optional
from sqlalchemy.orm import Session
from app.core.exceptions import ProviderError, ValidationError
from app.database.models import FileRecord
from app.router.omni_router import OmniRouter, omni_router
from app.security.file_validation import save_user_file, validate_image_bytes


class ImageService:
    """Generates images from text prompts via hosted AI APIs, validates image bytes,
    and stores outputs per user.
    """

    def __init__(self, router: Optional[OmniRouter] = None) -> None:
        self.router = router or omni_router

    async def generate_artifact(
        self,
        db: Session,
        user_id: str,
        prompt: str,
        width: int = 768,
        height: int = 768,
        project_id: Optional[str] = None,
    ) -> tuple[FileRecord, dict[str, Any]]:
        cleaned_prompt = (prompt or "").strip()
        if not cleaned_prompt:
            raise ValidationError("Please describe the image you would like to generate.")

        result = await self.router.route_image(
            db=db,
            prompt=cleaned_prompt,
            width=width,
            height=height,
            user_id=user_id,
        )

        # Strictly validate bytes, magic signature, MIME type, format, and dimensions
        try:
            meta = validate_image_bytes(result.image_bytes, result.mime_type)
        except ValidationError as exc:
            raise ProviderError(
                message="The image service returned an invalid or corrupted image. Please try again.",
                status_code=502,
                error_code="invalid_image_response",
                internal_detail=f"Image validation failed for {result.provider}/{result.model_id}: {exc.message}",
                retryable=False,
            )

        ext = meta["extension"]
        mime_type = meta["mime_type"]
        stored_name = save_user_file(user_id, ext, result.image_bytes)
        filename = f"generated_{stored_name[:8]}{ext}"

        record = FileRecord(
            user_id=user_id,
            project_id=project_id,
            original_name=filename,
            stored_name=stored_name,
            mime_type=mime_type,
            size_bytes=meta["size_bytes"],
            category="generated",
            extracted_text=cleaned_prompt,
        )
        db.add(record)
        db.commit()
        db.refresh(record)

        download_url = f"/api/v1/files/{record.id}/download"
        artifact = {
            "type": "image",
            "status": "completed",
            "filename": record.original_name,
            "name": record.original_name,
            "file_id": record.id,
            "url": download_url,
            "preview_url": download_url,
            "download_url": download_url,
            "mime_type": mime_type,
            "metadata": {
                "width": meta["width"],
                "height": meta["height"],
                "format": meta["format"],
                "size_bytes": meta["size_bytes"],
            },
        }
        return record, artifact

    async def generate(
        self,
        db: Session,
        user_id: str,
        prompt: str,
        width: int = 768,
        height: int = 768,
        project_id: Optional[str] = None,
    ) -> FileRecord:
        record, _ = await self.generate_artifact(
            db=db,
            user_id=user_id,
            prompt=prompt,
            width=width,
            height=height,
            project_id=project_id,
        )
        return record


image_service = ImageService()
