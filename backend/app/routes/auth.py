from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.security import (
    create_access_token,
    create_refresh_token,
    hash_password,
    verify_password,
)
from app.models.audit_event import ActorType
from app.models.device_token import DeviceToken
from app.models.user import User, UserRole
from app.schemas.auth import TokenResponse, UserLogin, UserRegister, UserResponse
from app.services import login_throttle
from app.services.audit import client_ip, record_audit

router = APIRouter()


# ── Register ──────────────────────────────────────────────────────────────────
@router.post("/register", response_model=UserResponse, status_code=201)
def register(payload: UserRegister, db: Session = Depends(get_db)):
    # Check email not already taken
    existing = db.query(User).filter(User.email == payload.email).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Email already registered"
        )

    # Create user
    user = User(
        email=payload.email,
        phone=payload.phone,
        full_name=payload.full_name,
        hashed_password=hash_password(payload.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# ── Login ─────────────────────────────────────────────────────────────────────
@router.post("/login", response_model=TokenResponse)
def login(request: Request, payload: UserLogin, db: Session = Depends(get_db)):
    # Find user
    user = db.query(User).filter(User.email == payload.email).first()
    ip = client_ip(request)
    privileged = user is not None and user.role != UserRole.USER

    # Too many wrong passwords recently? Refuse before even testing this one (429).
    login_throttle.check(db, email=payload.email, ip=ip, privileged=privileged)

    if not user or not verify_password(payload.password, user.hashed_password):
        # Count it (unknown emails too, so existence is not revealed by the limits).
        login_throttle.record_failure(
            db,
            email=payload.email,
            ip=ip,
            user_id=user.id if user else None,
            privileged=privileged,
        )
        db.commit()
        if user is not None and user.role != UserRole.USER:
            # Someone is guessing a privileged account's password: leave a trace.
            record_audit(
                db,
                action="auth.privileged_login_failed",
                actor_type=ActorType.USER,
                actor_id=user.id,
                ip=client_ip(request),
                details={"role": user.role},
            )
            db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password"
        )

    # Correct password: forget this account + IP's earlier mistakes.
    login_throttle.clear_pair(db, email=payload.email, ip=ip)
    db.commit()

    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is disabled")

    # Generate tokens
    token_data = {"sub": str(user.id)}
    if user.role != UserRole.USER:
        # Admin and factory: a short access token and NO refresh token. Logging in again is
        # the price of a stolen token being useless within minutes.
        record_audit(
            db,
            action="auth.privileged_login",
            actor_type=ActorType.USER,
            actor_id=user.id,
            ip=client_ip(request),
            details={"role": user.role},
        )
        db.commit()
        return TokenResponse(
            access_token=create_access_token(
                token_data, timedelta(minutes=settings.PRIVILEGED_TOKEN_MINUTES)
            ),
            refresh_token=None,
        )
    return TokenResponse(
        access_token=create_access_token(token_data),
        refresh_token=create_refresh_token(token_data),
    )


# ── Refresh access token ───────────────────────────────────────────────────────
class RefreshPayload(BaseModel):
    refresh_token: str


@router.post("/refresh", response_model=TokenResponse)
def refresh(payload: RefreshPayload, db: Session = Depends(get_db)):
    from app.core.security import create_access_token, create_refresh_token, decode_token

    token_data = decode_token(payload.refresh_token)
    if token_data is None or token_data.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
        )

    user_id = token_data.get("sub")
    if not isinstance(user_id, str) or not user_id.isdigit():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
        )
    user = db.query(User).filter(User.id == int(user_id)).first()

    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or disabled",
        )

    if user.role != UserRole.USER:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Privileged accounts must log in again",
        )

    new_token_data = {"sub": str(user.id)}
    return TokenResponse(
        access_token=create_access_token(new_token_data),
        refresh_token=create_refresh_token(new_token_data),
    )


# ── Get current user ──────────────────────────────────────────────────────────
@router.get("/me", response_model=UserResponse)
def get_me(user: User = Depends(get_current_user)):
    return user


# ── Register/update FCM device token ──────────────────────────────────────────
class FcmTokenPayload(BaseModel):
    fcm_token: str


@router.post("/fcm-token", status_code=200)
def register_fcm_token(
    payload: FcmTokenPayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    existing = db.query(DeviceToken).filter(DeviceToken.fcm_token == payload.fcm_token).first()

    if existing:
        existing.user_id = user.id
    else:
        db.add(DeviceToken(user_id=user.id, fcm_token=payload.fcm_token))

    db.commit()
    return {"status": "registered"}
