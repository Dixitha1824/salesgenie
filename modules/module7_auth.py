import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from pydantic import BaseModel, EmailStr
from jose import JWTError, jwt
from google.oauth2 import id_token as google_id_token
from google.auth.transport import requests as google_requests

from database.connection import get_db
from database.models import User

router = APIRouter(prefix="/auth", tags=["Auth"])

# ---------- Config ----------
# Set AUTH_SECRET_KEY in your .env file for production use.
# Falling back to a default locally so the app still runs without it,
# but tokens signed with the default key should never be trusted in prod.
SECRET_KEY = os.getenv("AUTH_SECRET_KEY", "dev-only-change-this-secret-key")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 24 hours

# Set GOOGLE_CLIENT_ID in your .env file to the OAuth Client ID configured
# in Google Cloud Console. Required for /auth/google to work.
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")

oauth2_scheme = HTTPBearer(auto_error=False)


# ---------- Pydantic Schemas ----------

class SignupRequest(BaseModel):
    username: str
    email: EmailStr
    password: str


class LoginRequest(BaseModel):
    identifier: str  # username OR email
    password: str


class GoogleLoginRequest(BaseModel):
    id_token: str


class UserResponse(BaseModel):
    id: int
    username: str
    email: str

    class Config:
        from_attributes = True


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse


# ---------- Password hashing (bcrypt) ----------

def hash_password(password: str) -> str:
    hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt())
    return hashed.decode("utf-8")


def verify_password(plain_password: str, hashed_password: Optional[str]) -> bool:
    if not hashed_password:
        # Google-only accounts have no local password to check against.
        return False
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"), hashed_password.encode("utf-8")
        )
    except ValueError:
        return False


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def get_current_user(
    token: HTTPAuthorizationCredentials = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if token is None:
    raise credentials_exception

try:
    payload = jwt.decode(
        token.credentials,
        SECRET_KEY,
        algorithms=[ALGORITHM]
    )
    user_id = payload.get("sub")

    if user_id is None:
        raise credentials_exception

except (JWTError, ValueError):
    raise credentials_exception

user = db.query(User).filter(User.id == int(user_id)).first()

if user is None:
    raise credentials_exception

return user


def _unique_username_from_email(email: str, db: Session) -> str:
    """Derive a username from an email's local part, appending a numeric
    suffix if that username is already taken (e.g. by a local account)."""
    base = email.split("@")[0]
    username = base
    suffix = 1
    while db.query(User).filter(User.username == username).first():
        suffix += 1
        username = f"{base}{suffix}"
    return username


# ---------- 1. Signup ----------
@router.post("/signup", response_model=UserResponse)
def signup(payload: SignupRequest, db: Session = Depends(get_db)):
    username = payload.username.strip()
    email = payload.email.strip().lower()

    if len(username) < 3:
        raise HTTPException(status_code=400, detail="Username must be at least 3 characters.")

    if len(payload.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")

    existing = db.query(User).filter(
        (User.username == username) | (User.email == email)
    ).first()

    if existing:
        raise HTTPException(
            status_code=400,
            detail="An account with that username or email already exists.",
        )

    new_user = User(
        username=username,
        email=email,
        hashed_password=hash_password(payload.password),
        auth_provider="local",
    )

    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    return new_user


# ---------- 2. Login ----------
@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    identifier = payload.identifier.strip().lower()

    user = db.query(User).filter(
        (User.email == identifier) | (User.username.ilike(identifier))
    ).first()

    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=401,
            detail="Incorrect username/email or password.",
        )

    access_token = create_access_token(data={"sub": str(user.id)})

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": user,
    }


# ---------- 3. Google Login ----------
@router.post("/google", response_model=TokenResponse)
def google_login(payload: GoogleLoginRequest, db: Session = Depends(get_db)):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(
            status_code=500,
            detail="Google login is not configured on this server.",
        )

    try:
        idinfo = google_id_token.verify_oauth2_token(
            payload.id_token, google_requests.Request(), GOOGLE_CLIENT_ID
        )
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid Google ID token.")

    google_id = idinfo.get("sub")
    email = (idinfo.get("email") or "").strip().lower()

    if not google_id or not email:
        raise HTTPException(status_code=401, detail="Google token missing required claims.")

    if not idinfo.get("email_verified", False):
        raise HTTPException(status_code=401, detail="Google email is not verified.")

    # 1. Existing Google-linked account
    user = db.query(User).filter(User.google_id == google_id).first()

    if not user:
        # 2. An existing local account with the same email - link it
        user = db.query(User).filter(User.email == email).first()
        if user:
            user.google_id = google_id
        else:
            # 3. Brand-new account
            user = User(
                username=_unique_username_from_email(email, db),
                email=email,
                hashed_password=None,
                auth_provider="google",
                google_id=google_id,
            )
            db.add(user)

        db.commit()
        db.refresh(user)

    access_token = create_access_token(data={"sub": str(user.id)})

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": user,
    }


# ---------- 4. Current user (for validating a stored token) ----------
@router.get("/me", response_model=UserResponse)
def read_current_user(current_user: User = Depends(get_current_user)):
    return current_user