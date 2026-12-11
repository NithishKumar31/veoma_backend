import secrets
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session
from ..config import FIREBASE_AUTO_CREATE_USER, SUPER_ADMIN_EMAIL
from ..database import get_db
from ..models import User
from ..schemas import Token, LoginRequest, FirebaseLoginRequest, UserResponse
from ..services.firebase_auth import verify_firebase_id_token
from ..auth import (
    verify_password, get_password_hash, create_access_token,
    get_current_user, log_audit, ACCESS_TOKEN_EXPIRE_MINUTES
)

router = APIRouter(prefix="/api/auth", tags=["Authentication"])


def _issue_user_token(user: User, db: Session, remarks: str) -> dict:
    """Create a backend JWT, log the login event, and format the Token response."""
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": user.username, "role": user.role, "id": user.id},
        expires_delta=access_token_expires
    )

    log_audit(
        db=db,
        user=user,
        action="LOGIN",
        module="AUTH",
        record_id=user.id,
        remarks=remarks
    )
    db.commit()

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "full_name": user.full_name,
            "role": user.role,
            "permissions": user.permissions or {}
        }
    }


def _generate_unique_username(db: Session, email: str) -> str:
    """Generate a unique username derived from an email address."""
    base = email.split("@")[0].lower()[:48] or "user"
    candidate = base
    while db.query(User).filter(User.username == candidate).first():
        candidate = f"{base}_{secrets.token_hex(3)}"
    return candidate


@router.post("/login", response_model=Token)
def login(login_req: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.username == login_req.username).first()
    if not user or not verify_password(login_req.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated. Contact administrator."
        )

    return _issue_user_token(user, db, f"User {user.username} logged in successfully")


@router.post("/firebase", response_model=Token)
def firebase_login(req: FirebaseLoginRequest, db: Session = Depends(get_db)):
    """Verify a Firebase ID token (Google or Email/Password) and issue a backend JWT."""
    decoded = verify_firebase_id_token(req.id_token)
    email = (decoded.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Firebase account does not have an email address."
        )

    provider = (decoded.get("firebase") or {}).get("sign_in_provider", "firebase")
    is_super_admin = bool(SUPER_ADMIN_EMAIL and email == SUPER_ADMIN_EMAIL)
    target_role = "SUPER_ADMIN" if is_super_admin else "SUB_ADMIN"
    user = db.query(User).filter(func.lower(User.email) == email).first()

    if not user:
        if not FIREBASE_AUTO_CREATE_USER and not is_super_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No account found for this email. Contact an administrator."
            )
        full_name = (decoded.get("name") or email.split("@")[0]).strip()
        user = User(
            username=_generate_unique_username(db, email),
            email=email,
            full_name=full_name,
            role=target_role,
            permissions={},
            password_hash=get_password_hash(secrets.token_urlsafe(32)),
            is_active=True,
        )
        db.add(user)
        db.flush()
    elif user.role != target_role:
        user.role = target_role
        db.flush()

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated. Contact administrator."
        )

    return _issue_user_token(user, db, f"User {user.username} logged in via Firebase ({provider})")

@router.get("/me", response_model=UserResponse)
def get_current_user_profile(current_user: User = Depends(get_current_user)):
    return current_user

@router.post("/change-password")
def change_password(
    data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    old_password = data.get("old_password")
    new_password = data.get("new_password")
    if not old_password or not new_password:
        raise HTTPException(status_code=400, detail="Both old and new passwords are required")

    if not verify_password(old_password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    current_user.password_hash = get_password_hash(new_password)
    log_audit(
        db=db,
        user=current_user,
        action="UPDATE",
        module="AUTH",
        record_id=current_user.id,
        remarks="Password changed"
    )
    db.commit()
    return {"message": "Password changed successfully"}
