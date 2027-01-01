import re
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile, status
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import FileRecord, User
from app.database.session import get_db
from app.schemas.multimodal import (
    ImageGenerationRequest,
    ImageTransformRequest,
    MultimodalResultResponse,
    OCRRequest,
    RenderPreviewRequest,
    RerankRequest,
    SemanticSearchRequest,
    TTSRequest,
    VideoQuestionRequest,
    VisionAnalysisRequest,
)
from app.security.dependencies import get_current_user
from app.security.file_validation import (
    save_user_file,
    validate_audio_upload,
    validate_upload,
    validate_video_upload,
)
from app.services.embedding_service import embedding_service
from app.services.image_service import image_service
from app.services.ocr_service import ocr_service
from app.services.rendering_service import rendering_service
from app.services.rerank_service import rerank_service
from app.services.speech_service import speech_service
from app.services.video_service import detect_video_tools, video_service
from app.services.vision_service import vision_service

router = APIRouter(prefix="/multimodal", tags=["Multimodal"])


@router.post("/image/generate", response_model=MultimodalResultResponse)
async def generate_image(
    payload: ImageGenerationRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    record, artifact = await image_service.generate_artifact(
        db=db,
        user_id=current_user.id,
        prompt=payload.prompt,
        width=payload.width,
        height=payload.height,
    )
    return MultimodalResultResponse(
        success=True,
        file_id=record.id,
        url=artifact["download_url"],
        data=artifact,
    )


@router.get("/image/presets", response_model=MultimodalResultResponse)
def list_image_transform_presets(
    current_user: User = Depends(get_current_user),
):
    return MultimodalResultResponse(
        success=True,
        data={"presets": image_service.list_presets()},
    )


@router.post("/image/transform", response_model=MultimodalResultResponse)
async def transform_image(
    payload: ImageTransformRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    record, artifact = await image_service.transform_artifact(
        db=db,
        user_id=current_user.id,
        reference_file_id=payload.reference_file_id,
        prompt=payload.prompt,
        preset_id=payload.preset_id,
        strength=payload.strength,
        enhance_prompt=payload.enhance_prompt,
        allow_community_provider=payload.allow_community_provider,
        width=payload.width,
        height=payload.height,
    )
    return MultimodalResultResponse(
        success=True,
        file_id=record.id,
        url=artifact["download_url"],
        data=artifact,
    )


@router.post("/vision/analyze", response_model=MultimodalResultResponse)
async def analyze_image(
    payload: VisionAnalysisRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    text = await vision_service.analyze_image(
        db=db,
        user_id=current_user.id,
        file_id=payload.file_id,
        prompt=payload.prompt,
    )
    return MultimodalResultResponse(success=True, result_text=text)


@router.post("/ocr/extract", response_model=MultimodalResultResponse)
async def ocr_extract(
    payload: OCRRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    text = await ocr_service.extract_text_from_file(
        db=db,
        user_id=current_user.id,
        file_id=payload.file_id,
    )
    return MultimodalResultResponse(success=True, result_text=text)


def _prepare_tts_text(text: str) -> str:
    """Cleans markdown syntax and skips bulky code blocks so TTS stays fast and natural."""
    cleaned = re.sub(r"```[a-zA-Z0-9_.-]*\n?[\s\S]*?```", " (code block omitted). ", text or "")
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"[*_#]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > 1800:
        cut = cleaned[:1800].rsplit(" ", 1)[0]
        cleaned = (cut or cleaned[:1800]).strip()
    return cleaned


@router.post("/speech/transcribe", response_model=MultimodalResultResponse)
async def speech_to_text(
    audio: UploadFile = File(...),
    language: Optional[str] = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    raw_bytes = await audio.read()
    try:
        mime = validate_audio_upload(
            audio.filename or "recording.webm", audio.content_type, raw_bytes
        )
        lang_hint = (language or "").strip().lower()
        if lang_hint in ("", "auto"):
            lang_hint_opt = None
        elif lang_hint in ("en", "hi", "mr"):
            lang_hint_opt = lang_hint
        else:
            lang_hint_opt = None
        transcript = await speech_service.speech_to_text(
            db=db,
            user_id=current_user.id,
            audio_bytes=raw_bytes,
            mime_type=mime,
            language=lang_hint_opt,
        )
        return MultimodalResultResponse(success=True, result_text=(transcript or "").strip())
    finally:
        # Ensure uploaded audio stream is released immediately (never retained on disk)
        await audio.close()


@router.post("/speech/synthesize")
async def text_to_speech(
    payload: TTSRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    spoken_text = _prepare_tts_text(payload.text)
    if not spoken_text:
        raise ValidationError("Please provide non-empty text to read aloud.")
    lang_hint = (payload.language or "").strip().lower()
    lang_opt = lang_hint if lang_hint in ("en", "hi", "mr") else None
    audio_bytes, mime_type = await speech_service.text_to_speech(
        db=db,
        text=spoken_text,
        voice=payload.voice,
        user_id=current_user.id,
        language=lang_opt,
    )
    return Response(
        content=audio_bytes,
        media_type=mime_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.post("/documents/{file_id}/index", response_model=MultimodalResultResponse)
async def index_document(
    file_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    record = (
        db.query(FileRecord)
        .filter(FileRecord.id == file_id, FileRecord.user_id == current_user.id)
        .first()
    )
    if not record:
        raise NotFoundError("File not found.")
    count = await embedding_service.index_file_chunks(
        db=db,
        user_id=current_user.id,
        file_record=record,
    )
    return MultimodalResultResponse(success=True, data={"chunks_indexed": count})


@router.post("/search", response_model=MultimodalResultResponse)
async def semantic_search(
    payload: SemanticSearchRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    results = await embedding_service.semantic_search(
        db=db,
        user_id=current_user.id,
        query=payload.query,
        file_ids=payload.file_ids or None,
        top_k=payload.top_k,
    )
    return MultimodalResultResponse(success=True, data={"results": results})


@router.post("/rerank", response_model=MultimodalResultResponse)
async def rerank_documents(
    payload: RerankRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    results = await rerank_service.rerank(
        db=db,
        user_id=current_user.id,
        query=payload.query,
        documents=payload.documents,
        top_k=payload.top_k,
    )
    return MultimodalResultResponse(success=True, data={"results": results})


@router.post("/render/preview", response_model=MultimodalResultResponse)
def render_preview(
    payload: RenderPreviewRequest,
    current_user: User = Depends(get_current_user),
):
    html_doc = rendering_service.build_preview_document(payload.content, title=payload.title)
    return MultimodalResultResponse(success=True, result_text=html_doc)


@router.get("/capabilities")
def get_multimodal_capabilities(
    current_user: User = Depends(get_current_user),
):
    cfg = get_settings()
    video_tools = detect_video_tools()
    return {
        "image_generation": True,
        "vision_analysis": True,
        "speech_to_text": True,
        "text_to_speech": True,
        "video_upload": True,
        "video_understanding": bool(video_tools["available"]),
        "video_tools": video_tools,
        "limits": {
            "max_video_upload_mb": int(cfg.MAX_VIDEO_UPLOAD_SIZE_MB),
            "max_video_frames": int(cfg.MAX_VIDEO_FRAMES),
            "max_video_duration_seconds": int(cfg.MAX_VIDEO_DURATION_SECONDS),
        },
    }


@router.post("/video/upload", response_model=MultimodalResultResponse, status_code=status.HTTP_201_CREATED)
async def upload_video(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    raw_bytes = await file.read()
    try:
        safe_name, ext, mime_type = validate_video_upload(
            file.filename or "video.mp4",
            file.content_type,
            raw_bytes,
        )
        stored_name = save_user_file(current_user.id, ext, raw_bytes)
        record = FileRecord(
            user_id=current_user.id,
            original_name=safe_name,
            stored_name=stored_name,
            mime_type=mime_type,
            size_bytes=len(raw_bytes),
            category="upload",
            extracted_text="",
        )
        db.add(record)
        db.commit()
        db.refresh(record)
        video_tools = detect_video_tools()
        return MultimodalResultResponse(
            success=True,
            file_id=record.id,
            url=f"/api/v1/files/{record.id}/download",
            data={
                "id": record.id,
                "original_name": record.original_name,
                "mime_type": record.mime_type,
                "size_bytes": record.size_bytes,
                "video_tools": video_tools,
                "download_url": f"/api/v1/files/{record.id}/download",
            },
        )
    finally:
        await file.close()


@router.post("/video/{file_id}/summarize", response_model=MultimodalResultResponse)
async def summarize_video(
    file_id: str,
    max_frames: Optional[int] = Query(default=None, ge=1, le=12),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = await video_service.summarize_video(
        db,
        user_id=current_user.id,
        file_id=file_id,
        max_frames=max_frames,
    )
    return MultimodalResultResponse(
        success=bool(res.get("success")),
        file_id=res.get("file_id"),
        result_text=res.get("result_text"),
        data=res,
    )


@router.post("/video/{file_id}/ask", response_model=MultimodalResultResponse)
async def ask_video(
    file_id: str,
    payload: VideoQuestionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = await video_service.ask_video_question(
        db,
        user_id=current_user.id,
        file_id=file_id,
        question=payload.question,
        max_frames=payload.max_frames,
    )
    return MultimodalResultResponse(
        success=bool(res.get("success")),
        file_id=res.get("file_id"),
        result_text=res.get("result_text"),
        data=res,
    )
