from pathlib import Path
from typing import Optional
from sqlalchemy.orm import Session
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import FileRecord
from app.security.file_validation import resolve_user_storage_path
from app.services.document_service import document_service
from app.services.vision_service import VisionService, vision_service


class OCRService:
    """Extracts text from images (via hosted vision API) and PDFs (via Python extraction)."""

    def __init__(self, vision: Optional[VisionService] = None) -> None:
        self.vision = vision or vision_service

    async def extract_text_from_file(
        self,
        db: Session,
        user_id: str,
        file_id: str,
    ) -> str:
        record = (
            db.query(FileRecord)
            .filter(FileRecord.id == file_id, FileRecord.user_id == user_id)
            .first()
        )
        if not record:
            raise NotFoundError("File not found.")

        if record.mime_type.startswith("image/"):
            text = await self.vision.analyze_image(
                db=db,
                user_id=user_id,
                file_id=file_id,
                prompt=(
                    "Extract all visible text from this image accurately, preserving line breaks "
                    "and structure. Output only the extracted text."
                ),
            )
            record.extracted_text = text
            db.commit()
            return text

        path = resolve_user_storage_path(user_id, record.stored_name)
        if not path.exists():
            raise NotFoundError("Stored file is missing.")
        ext = Path(record.original_name).suffix.lower()
        if ext in (".pdf", ".txt", ".md", ".csv", ".json", ".docx"):
            text = document_service.extract_text(path, ext)
            if not text:
                raise ValidationError(
                    "No embedded text was found in this document. If it is a scanned document, upload page images for text extraction."
                )
            record.extracted_text = text
            db.commit()
            return text

        raise ValidationError("Unsupported file type for text extraction.")


ocr_service = OCRService()
