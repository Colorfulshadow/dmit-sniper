"""Shared FastAPI dependencies, authentication guards, and standardized error responses."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from backend.config import Settings, get_settings
from backend.core.events import AsyncEventBus
from backend.core.security import (
    SESSION_COOKIE_NAME,
    SecretManager,
    extract_bearer_token,
    verify_constant_time_token,
)
from backend.core.types import BrowserDriverAdapter
from backend.infra.db.engine import DatabaseManager
from backend.infra.db.repositories import SystemSettingsRepository


class ApiError(HTTPException):
    """Structured API error formatting responses as `{"error": {"code": ..., "message": ...}}`."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        super().__init__(
            status_code=status_code,
            detail={"error": {"code": code, "message": message}},
            headers=headers,
        )


def error_json_response(
    status_code: int,
    code: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
        headers=headers,
    )


def install_error_handlers(app: FastAPI) -> None:
    """Register unified `{"error": {"code": "...", "message": "..."}}` exception handlers on FastAPI."""

    @app.exception_handler(ApiError)
    async def _handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return error_json_response(
            exc.status_code,
            exc.code,
            exc.message,
            headers=exc.headers,
        )

    @app.exception_handler(HTTPException)
    async def _handle_http_exception(_request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict) and isinstance(exc.detail.get("error"), dict):
            err = exc.detail["error"]
            return error_json_response(
                exc.status_code,
                str(err.get("code") or f"HTTP_{exc.status_code}"),
                str(err.get("message") or f"HTTP {exc.status_code}"),
                headers=exc.headers,
            )
        msg = str(exc.detail) if exc.detail else f"HTTP {exc.status_code}"
        code = "UNAUTHORIZED" if exc.status_code == 401 else f"HTTP_{exc.status_code}"
        return error_json_response(exc.status_code, code, msg, headers=exc.headers)


def get_app_settings(conn: HTTPConnection) -> Settings:
    cfg = getattr(conn.app.state, "settings", None)
    if isinstance(cfg, Settings):
        return cfg
    return get_settings()


def get_db_manager(conn: HTTPConnection) -> DatabaseManager:
    db = getattr(conn.app.state, "db", None)
    if db is None:
        raise ApiError(503, "DB_UNAVAILABLE", "数据库尚未初始化")
    return db


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield a transactional SQLAlchemy AsyncSession per request."""
    db_mgr = get_db_manager(request)
    async with db_mgr.session() as session:
        yield session


def get_event_bus(request: Request) -> AsyncEventBus:
    bus = getattr(request.app.state, "event_bus", None)
    if bus is None:
        bus = AsyncEventBus()
        request.app.state.event_bus = bus
    return bus


def get_browser(request: Request) -> BrowserDriverAdapter:
    browser = getattr(request.app.state, "browser", None)
    if browser is None:
        raise ApiError(503, "BROWSER_UNAVAILABLE", "浏览器引擎尚未初始化")
    return browser


def get_secret_manager(conn: HTTPConnection) -> SecretManager:
    mgr = getattr(conn.app.state, "secret_manager", None)
    if isinstance(mgr, SecretManager):
        return mgr
    cfg = get_app_settings(conn)
    mgr = SecretManager.from_settings(cfg)
    conn.app.state.secret_manager = mgr
    return mgr


def get_scheduler(request: Request) -> Any:
    return getattr(request.app.state, "scheduler", None)


def get_session_guard(request: Request) -> Any:
    return getattr(request.app.state, "session_guard", None)


def get_checkout(request: Request) -> Any:
    return getattr(request.app.state, "checkout", None)


def get_notification_hub(request: Request) -> Any:
    return getattr(request.app.state, "notification_hub", None) or getattr(
        request.app.state,
        "notify_hub",
        None,
    )


async def authenticate_connection(conn: HTTPConnection) -> str | None:
    """Verify admin identity on either an HTTP Request or a WebSocket connection.

    Accepts:
    1. HMAC-signed `dmit_session` HttpOnly cookie
    2. `Authorization: Bearer <API_BEARER_TOKEN>`
    """
    secret_mgr = get_secret_manager(conn)
    cfg = get_app_settings(conn)

    cookie_token = conn.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token:
        session_info = secret_mgr.verify_session(cookie_token)
        if session_info and session_info.get("username"):
            return str(session_info["username"])

    bearer = extract_bearer_token(conn.headers.get("Authorization"))
    if bearer:
        expected_api_token = cfg.API_BEARER_TOKEN
        if not expected_api_token:
            db_mgr = getattr(conn.app.state, "db", None)
            if db_mgr is not None:
                async with db_mgr.session() as session:
                    repo = SystemSettingsRepository(session, secret_mgr)
                    expected_api_token = await repo.get_value("API_BEARER_TOKEN", "")
        if verify_constant_time_token(bearer, expected_api_token):
            return cfg.ADMIN_USERNAME or "admin"

    return None


async def require_admin(request: Request) -> str:
    """FastAPI dependency enforcing admin authentication via session cookie or Bearer token."""
    username = await authenticate_connection(request)
    if not username:
        raise ApiError(
            status_code=401,
            code="UNAUTHORIZED",
            message="未登录或管理员会话已失效，请重新登录",
        )
    return username


async def require_trigger_token(request: Request) -> None:
    """FastAPI dependency enforcing constant-time `X-Trigger-Token` (or Bearer) check for inbound webhooks."""
    provided = request.headers.get("X-Trigger-Token")
    if not provided:
        provided = extract_bearer_token(request.headers.get("Authorization"))

    cfg = get_app_settings(request)
    secret_mgr = get_secret_manager(request)
    expected = ""

    db_mgr = getattr(request.app.state, "db", None)
    if db_mgr is not None:
        async with db_mgr.session() as session:
            repo = SystemSettingsRepository(session, secret_mgr)
            expected = await repo.get_value("INBOUND_WEBHOOK_TOKEN", "")

    if not expected:
        expected = cfg.INBOUND_WEBHOOK_TOKEN

    if not expected or not expected.strip():
        raise ApiError(
            status_code=403,
            code="TRIGGER_TOKEN_UNCONFIGURED",
            message="入站 Webhook 抢购触发令牌未配置，拒绝执行",
        )

    if not provided or not verify_constant_time_token(provided, expected):
        raise ApiError(
            status_code=401,
            code="UNAUTHORIZED",
            message="入站触发令牌无效或缺失",
        )
