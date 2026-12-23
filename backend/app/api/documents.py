from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from app.database.models import User
from app.database.session import get_db
from app.schemas.documents import (
    DocumentAskRequest,
    DocumentCompareRequest,
    DocumentExtractRequest,
    DocumentSummarizeRequest,
)
from app.security.dependencies import get_current_user
from app.services.research_service import research_service

router = APIRouter(prefix="/documents", tags=["Documents & Research"])


@router.get("")
def list_documents(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return {"documents": research_service.list_user_documents(db, current_user.id)}


@router.get("/{file_id}/info")
def get_document_info(
    file_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return research_service.get_document_info(db, current_user.id, file_id)


@router.post("/{file_id}/summarize")
async def summarize_document(
    file_id: str,
    payload: DocumentSummarizeRequest = DocumentSummarizeRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await research_service.summarize_document(
        db,
        user_id=current_user.id,
        file_id=file_id,
        focus=payload.focus,
        max_words=payload.max_words,
    )


@router.post("/ask")
async def ask_documents(
    payload: DocumentAskRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await research_service.ask_documents(
        db,
        user_id=current_user.id,
        file_ids=payload.file_ids,
        question=payload.question,
        top_k=payload.top_k,
    )


@router.post("/compare")
async def compare_documents(
    payload: DocumentCompareRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await research_service.compare_documents(
        db,
        user_id=current_user.id,
        file_ids=payload.file_ids,
        aspect=payload.aspect,
    )


@router.post("/{file_id}/extract")
async def extract_document_structure(
    file_id: str,
    payload: DocumentExtractRequest = DocumentExtractRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await research_service.extract_structured(
        db,
        user_id=current_user.id,
        file_id=file_id,
        fields=payload.fields,
        include_ai_summary=payload.include_ai_summary,
    )
