from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit
from app.config import settings
from app.database import get_db
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.user import TokenResponse, UserCreate, UserResponse
from app.security import (
    create_access_token,
    current_user,
    hash_password,
    require_role,
    verify_login,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    # Never limited by username alone: anyone could then lock an admin out.
    address = request.client.host if request.client else "unknown"
    per_address = f"login:{address}"
    per_user = f"login:{address}:{form.username[:64]}"
    # Counted before checking and refunded on success, so a parallel burst cannot slip past.
    if not limiter.allow(per_address, settings.login_failures_per_address) or not limiter.allow(
        per_user, settings.login_failures_per_user
    ):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed logins; try again in a minute",
            headers={"Retry-After": "60"},
        )

    user = db.query(User).filter(User.username == form.username).first()
    success = verify_login(user, form.password)
    audit.record(
        db,
        # An unknown name is not stored: people type passwords in the wrong box.
        actor=user.username if user else "unknown",
        actor_type="human",
        action="auth.login" if success else "auth.login_failed",
        resource=f"users/{user.username}" if user else "users/unknown",
        request=request,
    )
    db.commit()
    # One message for both cases: revealing which half was wrong helps attackers
    # enumerate usernames.
    if not success:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    limiter.refund(per_address)
    limiter.refund(per_user)
    return TokenResponse(
        access_token=create_access_token(user),
        expires_in_minutes=settings.jwt_expire_minutes,
    )


@router.get("/me", response_model=UserResponse)
def read_me(user: User = Depends(current_user)):
    return user


@router.post("/users", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: UserCreate,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_role("admin")),
):
    user = User(
        username=payload.username,
        password_hash=hash_password(payload.password),
        role=payload.role,
    )
    db.add(user)
    audit.record(
        db,
        actor=admin.username,
        actor_type="human",
        action="user.create",
        resource=f"users/{payload.username}",
        detail={"role": payload.role},
        request=request,
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Username already exists"
        ) from None
    db.refresh(user)
    return user
