"""JWT authentication endpoints and dependencies."""

import jwt
import uuid

from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jwt.exceptions import InvalidTokenError
from pydantic import BaseModel, Field, SecretStr, model_validator
from typing import Annotated, Self

from app.api.errors import RequestRejection
from app.config.settings import settings
from app.services import accounts
from database.session import get_db
from database.accounts.models import UserTable
from sqlalchemy.ext.asyncio import AsyncSession


router = APIRouter()

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token", auto_error=False)
SESSION_COOKIE = "__Host-research_session"


class Token(BaseModel):
    access_token: str
    token_type: str


class RegistrationRequest(BaseModel):
    """Credentials and identity details for a new account."""

    username: str = Field(min_length=3, max_length=30)
    email: str = Field(min_length=3, max_length=100)
    password: str = Field(min_length=8, max_length=128)


class RegisteredUser(BaseModel):
    """Safe representation of a newly created user."""

    id: uuid.UUID
    username: str
    email: str


class SessionUser(RegisteredUser):
    """Browser-visible identity without credentials."""

    must_change_password: bool


def require_same_origin(request: Request) -> None:
    """Reject cross-site and origin-less browser mutations, including login."""
    expected = settings.browser_origin or str(request.base_url).rstrip("/")
    if request.headers.get("origin") != expected:
        raise RequestRejection(
            status_code=403,
            detail="Matching Origin header required",
            reason="origin_mismatch",
        )


# ------------------------------------------
# PASSWORDS
# ------------------------------------------


class PasswordMismatchError(ValueError):
    """A password-change request whose two new passwords differ."""

    def __init__(self):
        super().__init__("Passwords do not match.")


class CredentialsException(HTTPException):
    """Invalid HTTP credentials exception"""

    def __init__(self):
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )


class PasswordChangeRequest(BaseModel):
    """Password change"""

    old_password: SecretStr
    new_password: SecretStr
    retyped_new_password: SecretStr

    @model_validator(mode="after")
    def check_passwords_match(self) -> Self:
        if self.new_password != self.retyped_new_password:
            raise PasswordMismatchError()
        return self


# ------------------------------------------
# USER
# ------------------------------------------


async def get_authenticated_user(
    request: Request,
    token: Annotated[str | None, Depends(oauth2_scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UserTable:
    """Resolve an active browser session or versioned Bearer JWT."""
    if request.headers.get("authorization") is None:
        cookie = request.cookies.get(SESSION_COOKIE)
        if cookie is None:
            raise CredentialsException()
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            require_same_origin(request)
        user = await accounts.browser_session_user(db, cookie)
        if user is None:
            raise CredentialsException()
        return user
    if token is None:
        raise CredentialsException()
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY.get_secret_value(),
            algorithms=[settings.ALGORITHM],
            options={"require": ["exp", "sub", "ver"]},
        )
        subject, version = payload["sub"], payload["ver"]
        if not isinstance(subject, str) or type(version) is not int:
            raise CredentialsException()
        user_id = uuid.UUID(subject)
    except (InvalidTokenError, ValueError) as exc:
        raise CredentialsException() from exc

    user = await accounts.bearer_token_user(db, user_id, version)
    if user is None:
        raise CredentialsException()
    return user


async def get_current_user(
    user: Annotated[UserTable, Depends(get_authenticated_user)],
) -> UserTable:
    """Resolve a user authorised for normal application endpoints."""

    if user.must_change_password:
        raise RequestRejection(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password change required before using the application",
            reason="password_change_required",
        )
    return user


async def get_trusted_user(
    user: Annotated[UserTable, Depends(get_current_user)],
) -> UserTable:
    """Authorize standalone costly work only for operator-trusted accounts."""
    if user.has_trial_limits:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Standalone SEC preparation requires a trusted account",
        )
    return user


def create_access_token(
    user_id: uuid.UUID,
    expires_delta: timedelta | None = None,
    *,
    credential_version: int = 0,
) -> str:
    """Create an access JWT token"""

    to_encode = {"sub": str(user_id), "ver": credential_version}
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(
        to_encode, settings.SECRET_KEY.get_secret_value(), settings.ALGORITHM
    )
    return encoded_jwt


# ------------------------------------------
# API ENDPOINTS
# ------------------------------------------


@router.post("/auth/token")
async def login_for_access_token(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Token:
    """Endpoint for token authentication"""

    try:
        user = await accounts.log_in(
            db, username=form_data.username, password=form_data.password
        )
    except accounts.InvalidCredentialsError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        user.id, access_token_expires, credential_version=user.credential_version
    )

    return Token(access_token=access_token, token_type="bearer")


@router.post("/auth/session")
async def login_browser(
    request: Request,
    response: Response,
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SessionUser:
    """Issue a persistent, fixed-lifetime cookie after same-origin login."""
    require_same_origin(request)
    try:
        user, cookie = await accounts.open_browser_session(
            db,
            username=form_data.username,
            password=form_data.password,
            replacing=request.cookies.get(SESSION_COOKIE),
        )
    except accounts.InvalidCredentialsError as exc:
        raise CredentialsException() from exc
    response.set_cookie(
        SESSION_COOKIE,
        cookie,
        max_age=86400,
        secure=True,
        httponly=True,
        samesite="strict",
        path="/",
    )
    return SessionUser(
        id=user.id,
        username=user.username,
        email=user.email,
        must_change_password=user.must_change_password,
    )


@router.get("/auth/session")
async def read_browser_session(
    user: Annotated[UserTable, Depends(get_authenticated_user)],
) -> SessionUser:
    return SessionUser(
        id=user.id,
        username=user.username,
        email=user.email,
        must_change_password=user.must_change_password,
    )


@router.delete("/auth/session", status_code=204)
async def logout_browser(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Revoke the presented browser credential even if already expired."""
    require_same_origin(request)
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie:
        await accounts.close_browser_session(db, cookie)
    response.delete_cookie(
        SESSION_COOKIE, secure=True, httponly=True, samesite="strict", path="/"
    )


@router.post(
    "/auth/register",
    response_model=RegisteredUser,
    status_code=status.HTTP_201_CREATED,
)
async def register_user(
    registration: RegistrationRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> RegisteredUser:
    """Create an account with a securely hashed password."""
    if not settings.public_registration_enabled:
        raise HTTPException(status_code=403, detail="Public registration is disabled")
    try:
        user = await accounts.register(
            db,
            username=registration.username,
            email=registration.email,
            password=registration.password,
        )
    except accounts.AccountExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username or email is already registered",
        ) from exc

    return RegisteredUser(id=user.id, username=user.username, email=user.email)


@router.post(
    "/trial/change_password",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def change_user_password(
    request: PasswordChangeRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[UserTable, Depends(get_authenticated_user)],
) -> None:
    """Endpoint to change password"""
    try:
        await accounts.change_password(
            db,
            user,
            current_password=request.old_password.get_secret_value(),
            new_password=request.new_password.get_secret_value(),
        )
    except accounts.CredentialsRevokedError as exc:
        raise CredentialsException() from exc
    except accounts.InvalidCurrentPasswordError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        ) from exc
