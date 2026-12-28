from typing import Optional
from sqlalchemy.orm import Session
from app.core.exceptions import NotFoundError
from app.database.models import Conversation, Project


def validate_project_ref(db: Session, user_id: str, project_id: Optional[str]) -> None:
    """Ensures a referenced project exists and belongs to the authenticated user."""
    if not project_id:
        return
    proj = db.query(Project).filter(Project.id == project_id, Project.user_id == user_id).first()
    if not proj:
        raise NotFoundError("Referenced project not found.")


def validate_conversation_ref(db: Session, user_id: str, conversation_id: Optional[str]) -> None:
    """Ensures a referenced conversation exists and belongs to the authenticated user."""
    if not conversation_id:
        return
    conv = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id, Conversation.user_id == user_id)
        .first()
    )
    if not conv:
        raise NotFoundError("Referenced conversation not found.")
