from typing import Optional
from sqlalchemy.orm import Session
from app.core.exceptions import NotFoundError
from app.database.models import Conversation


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
