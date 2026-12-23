from typing import Optional
from fastapi import Depends, Header
from sqlalchemy.orm import Session
from app.core.exceptions import AuthenticationError, AuthorizationError
from app.database.models import User
from app.database.session import get_db
from app.security.auth import decode_access_token, is_access_token_revoked


def get_current_user(
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthenticationError("Authentication required. Please sign in.")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise AuthenticationError("Authentication token is missing.")
    payload = decode_access_token(token)
    if is_access_token_revoked(db, payload.get("jti")):
        raise AuthenticationError("Your session has expired. Please sign in again.")
    user_id = payload.get("sub")
    user = db.query(User).filter(User.id == user_id, User.is_active.is_(True)).first()
    if not user:
        raise AuthenticationError("Account not found or inactive.")
    return user


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if (current_user.role or "").lower() != "admin":
        raise AuthorizationError("Administrator access is required to modify shared configurations.")
    return current_user


def get_user_from_token(token: str, db: Session) -> User:
    payload = decode_access_token(token)
    if is_access_token_revoked(db, payload.get("jti")):
        raise AuthenticationError("Your session has expired. Please sign in again.")
    user_id = payload.get("sub")
    user = db.query(User).filter(User.id == user_id, User.is_active.is_(True)).first()
    if not user:
        raise AuthenticationError("Account not found or inactive.")
    return user
