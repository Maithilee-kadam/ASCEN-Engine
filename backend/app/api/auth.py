from typing import Optional
from fastapi import APIRouter, Depends, Header, status
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import AuthenticationError, ValidationError
from app.database.models import User
from app.database.session import get_db
from app.schemas.auth import (
    ChangePasswordRequest,
    LogoutRequest,
    RefreshTokenRequest,
    TokenResponse,
    UpdateProfileRequest,
    UserLoginRequest,
    UserRegisterRequest,
    UserResponse,
)
from app.security.auth import (
    consume_refresh_session,
    create_access_token,
    create_refresh_token,
    decode_access_token,
    decode_refresh_token,
    hash_password,
    revoke_access_token,
    revoke_all_user_sessions,
    revoke_refresh_session,
    store_refresh_session,
    verify_password,
)
from app.security.dependencies import get_current_user

router = APIRouter(prefix="/auth", tags=["Authentication"])


def _issue_session_tokens(db: Session, user: User) -> TokenResponse:
    settings = get_settings()
    access_token = create_access_token(subject=user.id)
    refresh_token, refresh_jti, refresh_exp = create_refresh_token(subject=user.id)
    store_refresh_session(db, user.id, refresh_jti, refresh_exp)
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        refresh_expires_in=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        user=UserResponse.model_validate(user),
    )


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
def register(payload: UserRegisterRequest, db: Session = Depends(get_db)):
    email = payload.email.lower().strip()
    existing = db.query(User).filter(User.email == email).first()
    if existing:
        raise ValidationError("An account with this email already exists.")

    user = User(
        email=email,
        full_name=payload.full_name,
        password_hash=hash_password(payload.password),
        preferences={"theme": "light", "voice_output": False},
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    return _issue_session_tokens(db, user)


@router.post("/login", response_model=TokenResponse)
def login(payload: UserLoginRequest, db: Session = Depends(get_db)):
    email = payload.email.lower().strip()
    user = db.query(User).filter(User.email == email, User.is_active.is_(True)).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise AuthenticationError("Incorrect email or password.")

    return _issue_session_tokens(db, user)


@router.post("/refresh", response_model=TokenResponse)
def refresh_session(payload: RefreshTokenRequest, db: Session = Depends(get_db)):
    decoded = decode_refresh_token(payload.refresh_token)
    user_id = decoded.get("sub")
    jti = decoded.get("jti")
    if not user_id or not jti:
        raise AuthenticationError("Invalid refresh token.")

    if not consume_refresh_session(db, user_id, jti):
        raise AuthenticationError("Your session has expired. Please sign in again.")

    user = db.query(User).filter(User.id == user_id, User.is_active.is_(True)).first()
    if not user:
        raise AuthenticationError("Account not found or inactive.")

    return _issue_session_tokens(db, user)


@router.post("/logout")
def logout(
    payload: Optional[LogoutRequest] = None,
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        if token:
            try:
                decoded = decode_access_token(token)
                revoke_access_token(db, decoded)
            except AuthenticationError:
                pass
    if payload and payload.refresh_token:
        try:
            decoded_ref = decode_refresh_token(payload.refresh_token)
            if decoded_ref.get("jti"):
                revoke_refresh_session(db, decoded_ref["jti"])
        except AuthenticationError:
            pass
    return {"message": "Signed out successfully."}


@router.get("/me", response_model=UserResponse)
def get_me(current_user: User = Depends(get_current_user)):
    return UserResponse.model_validate(current_user)


@router.patch("/me", response_model=UserResponse)
def update_me(
    payload: UpdateProfileRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.full_name is not None:
        current_user.full_name = payload.full_name.strip()
    if payload.preferences is not None:
        merged = dict(current_user.preferences or {})
        merged.update(payload.preferences)
        current_user.preferences = merged
    db.commit()
    db.refresh(current_user)
    return UserResponse.model_validate(current_user)


@router.post("/change-password")
def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    if not verify_password(payload.current_password, current_user.password_hash):
        raise ValidationError("Your current password is incorrect.")
    current_user.password_hash = hash_password(payload.new_password)
    db.commit()
    revoke_all_user_sessions(db, current_user.id)
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        if token:
            try:
                revoke_access_token(db, decode_access_token(token))
            except AuthenticationError:
                pass
    return {"message": "Password updated successfully."}
