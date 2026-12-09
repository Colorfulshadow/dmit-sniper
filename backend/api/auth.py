"""Admin authentication REST endpoints (`/api/v1/auth/*` and `/api/v1/me`)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import (
    ApiError,
    authenticate_connection,
    get_app_settings,
    get_db,
    get_secret_manager,
)
from backend.core.security import (
    SESSION_COOKIE_NAME,
    SecretManager,
    session_cookie_options,
    verify_constant_time_token,
    verify_password,
)
from backend.infra.db.repositories import SystemSettingsRepository

router = APIRouter(prefix="/api/v1", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(default="admin", min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=512)


@router.post("/auth/login")
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db),
    secret_manager: SecretManager = Depends(get_secret_manager),
) -> dict[str, Any]:
    cfg = get_app_settings(request)
    settings_repo = SystemSettingsRepository(session, secret_manager)
    stored_username, stored_pw_hash = await settings_repo.get_admin_credentials()
    expected_username = stored_username or cfg.ADMIN_USERNAME or "admin"

    username_matches = verify_constant_time_token(payload.username.strip(), expected_username)
    if stored_pw_hash:
        password_matches = verify_password(payload.password, stored_pw_hash)
    else:
        password_matches = verify_constant_time_token(payload.password, cfg.ADMIN_PASSWORD)

    if not (username_matches and password_matches):
        raise ApiError(
            status_code=401,
            code="INVALID_CREDENTIALS",
            message="管理员账号或密码错误",
        )

    token = secret_manager.create_session(
        expected_username,
        ttl_seconds=cfg.SESSION_TTL_SECONDS,
    )
    forwarded_proto = (
        request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    )
    is_https = request.url.scheme == "https" or forwarded_proto == "https"
    cookie_opts = session_cookie_options(
        ttl_seconds=cfg.SESSION_TTL_SECONDS,
        secure=is_https,
    )
    response.set_cookie(value=token, **cookie_opts)
    return {
        "authenticated": True,
        "username": expected_username,
    }


@router.post("/auth/logout")
async def logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {
        "authenticated": False,
        "username": "",
    }


@router.get("/auth/me")
@router.get("/me")
async def auth_me(request: Request) -> dict[str, Any]:
    username = await authenticate_connection(request)
    if not username:
        return {
            "authenticated": False,
            "username": "",
        }
    return {
        "authenticated": True,
        "username": username,
    }
