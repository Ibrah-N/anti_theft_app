# app/core/dependencies.py

from collections.abc import Callable

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import decode_token
from app.models.audit_event import ActorType
from app.models.user import User, UserRole
from app.models.vehicle import Vehicle
from app.services.audit import client_ip, record_audit

bearer_scheme = HTTPBearer()


# ── Decode token + load real user ─────────────────────────────────────────────
def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    token = credentials.credentials
    payload = decode_token(token)

    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type — use an access token",
        )

    user_id = payload.get("sub")
    if not isinstance(user_id, str) or not user_id.isdigit():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing subject",
        )

    user = db.query(User).filter(User.id == int(user_id)).first()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is disabled",
        )

    return user


# ── Only some roles may call a route ──────────────────────────────────────────
def require_role(*roles: UserRole) -> Callable[..., User]:
    """Use as `Depends(require_role(UserRole.FACTORY))`.

    The role is read from the database on every request (get_current_user), so demoting or
    disabling an account takes effect immediately, not when its token expires. A refused
    attempt is written to the audit log: someone with a valid login probing privileged routes.
    """
    allowed = {role.value for role in roles}

    def check(
        request: Request,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> User:
        if user.role not in allowed:
            record_audit(
                db,
                action="authz.denied",
                actor_type=ActorType.USER,
                actor_id=user.id,
                target_type="route",
                target_id=request.url.path,
                ip=client_ip(request),
                details={"role": user.role, "required": sorted(allowed)},
            )
            db.commit()
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")
        return user

    return check


# ── Load the current user's vehicle ───────────────────────────────────────────
def get_current_vehicle(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Vehicle:
    vehicle = db.query(Vehicle).filter(Vehicle.owner_id == user.id).first()
    if not vehicle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No vehicle registered for this user",
        )
    return vehicle
