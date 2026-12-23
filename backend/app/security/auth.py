import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
import bcrypt
import jwt
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import AuthenticationError


def hash_password(password: str) -> str:
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            hashed_password.encode("utf-8"),
        )
    except Exception:
        return False


def create_access_token(
    subject: str,
    expires_delta: Optional[timedelta] = None,
    extra_claims: Optional[dict[str, Any]] = None,
) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    expire = now + (expires_delta or timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES))
    payload: dict[str, Any] = {
        "sub": subject,
        "jti": uuid.uuid4().hex,
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
        "type": "access",
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def create_refresh_token(
    subject: str,
    expires_delta: Optional[timedelta] = None,
    jti: Optional[str] = None,
) -> tuple[str, str, datetime]:
    """Creates a signed JWT refresh token. Returns (token, jti, expires_at_utc)."""
    settings = get_settings()
    now = datetime.now(timezone.utc)
    expire = now + (expires_delta or timedelta(days=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS))
    token_jti = jti or uuid.uuid4().hex
    payload: dict[str, Any] = {
        "sub": subject,
        "jti": token_jti,
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
        "type": "refresh",
    }
    token = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return token, token_jti, expire


def decode_access_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
        if payload.get("type") != "access" or not payload.get("sub"):
            raise AuthenticationError("Invalid authentication token.")
        return payload
    except jwt.ExpiredSignatureError:
        raise AuthenticationError("Your session has expired. Please sign in again.")
    except jwt.InvalidTokenError:
        raise AuthenticationError("Invalid authentication token.")


def decode_refresh_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
        if payload.get("type") != "refresh" or not payload.get("sub") or not payload.get("jti"):
            raise AuthenticationError("Invalid refresh token.")
        return payload
    except jwt.ExpiredSignatureError:
        raise AuthenticationError("Your session has expired. Please sign in again.")
    except jwt.InvalidTokenError:
        raise AuthenticationError("Invalid refresh token.")


def store_refresh_session(db: Session, user_id: str, jti: str, expires_at: datetime) -> None:
    from app.database.models import AuthSession

    db.add(AuthSession(user_id=user_id, token_jti=jti, expires_at=expires_at, revoked=False))
    db.commit()


def is_access_token_revoked(db: Session, jti: Optional[str]) -> bool:
    if not jti:
        return False
    from app.database.models import RevokedToken

    return db.query(RevokedToken.jti).filter(RevokedToken.jti == jti).first() is not None


def revoke_access_token(db: Session, payload: dict[str, Any]) -> None:
    jti = payload.get("jti")
    if not jti:
        return
    from app.database.models import RevokedToken

    exists = db.query(RevokedToken.jti).filter(RevokedToken.jti == jti).first()
    if exists:
        return
    exp_ts = payload.get("exp")
    expires_at = (
        datetime.fromtimestamp(int(exp_ts), tz=timezone.utc)
        if exp_ts
        else datetime.now(timezone.utc) + timedelta(hours=1)
    )
    db.add(RevokedToken(jti=jti, user_id=payload.get("sub"), expires_at=expires_at))
    db.commit()


def consume_refresh_session(db: Session, user_id: str, jti: str) -> bool:
    """Marks a valid unrevoked refresh session as used (rotation). Returns True if valid."""
    from app.database.models import AuthSession

    session = (
        db.query(AuthSession)
        .filter(
            AuthSession.token_jti == jti,
            AuthSession.user_id == user_id,
        )
        .first()
    )
    if not session or session.revoked:
        return False
    exp = session.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp <= datetime.now(timezone.utc):
        return False
    session.revoked = True
    db.commit()
    return True


def revoke_refresh_session(db: Session, jti: str) -> None:
    from app.database.models import AuthSession

    session = db.query(AuthSession).filter(AuthSession.token_jti == jti).first()
    if session and not session.revoked:
        session.revoked = True
        db.commit()


def revoke_all_user_sessions(db: Session, user_id: str) -> None:
    from app.database.models import AuthSession

    db.query(AuthSession).filter(
        AuthSession.user_id == user_id,
        AuthSession.revoked.is_(False),
    ).update({"revoked": True}, synchronize_session=False)
    db.commit()
