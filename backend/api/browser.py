"""Browser Guard status/verify/takeover APIs + admin-authenticated HTTP & WebSocket noVNC reverse proxy (`Q-01`)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request, Response, WebSocket, WebSocketDisconnect
import httpx
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
import websockets

from backend.api.deps import (
    ApiError,
    authenticate_connection,
    get_app_settings,
    get_browser,
    get_db,
    get_db_manager,
    get_event_bus,
    get_scheduler,
    get_session_guard,
    require_admin,
)
from backend.config import Settings
from backend.services.session_guard import SessionGuard

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/browser", tags=["browser"])

_ALLOWED_LOOPBACK_NOVNC_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_HOP_BY_HOP_HEADERS: frozenset[str] = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-encoding",
        "content-length",
    }
)


class TakeoverPayload(BaseModel):
    target_url: str | None = None


def _resolve_or_build_session_guard(request: Request) -> SessionGuard:
    guard = get_session_guard(request)
    if isinstance(guard, SessionGuard):
        return guard

    cfg = get_app_settings(request)
    guard = SessionGuard(
        db=get_db_manager(request),
        browser=get_browser(request),
        event_bus=get_event_bus(request),
        settings=cfg,
    )
    sched = get_scheduler(request)
    if sched is not None:
        guard.attach_scheduler(sched)
    request.app.state.session_guard = guard
    return guard


def _validate_novnc_upstream(cfg: Settings) -> tuple[str, int]:
    host = (cfg.NOVNC_HOST or "127.0.0.1").strip()
    if host not in _ALLOWED_LOOPBACK_NOVNC_HOSTS:
        raise ApiError(
            status_code=500,
            code="UNSAFE_NOVNC_HOST",
            message="noVNC 内部反代仅允许连接容器回环地址 (127.0.0.1)",
        )
    return host, int(cfg.NOVNC_PORT)


@router.get("/status")
async def get_browser_status(
    request: Request,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    guard = _resolve_or_build_session_guard(request)
    return await guard.get_status(session)


@router.post("/verify")
async def verify_browser_session(
    request: Request,
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    guard = _resolve_or_build_session_guard(request)
    return await guard.verify_and_recover()


@router.post("/takeover")
async def takeover_browser_session(
    request: Request,
    payload: TakeoverPayload | None = None,
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    guard = _resolve_or_build_session_guard(request)
    target = payload.target_url if payload is not None else None
    return await guard.open_takeover(target)


@router.api_route("/novnc", methods=["GET", "HEAD"])
@router.api_route("/novnc/{path:path}", methods=["GET", "HEAD"])
async def proxy_novnc_http(
    request: Request,
    path: str = "vnc.html",
    _admin: str = Depends(require_admin),
) -> Response:
    """Admin-authenticated HTTP static reverse proxy to internal container loopback noVNC (`127.0.0.1:6080`)."""
    cfg = get_app_settings(request)
    host, port = _validate_novnc_upstream(cfg)
    clean_path = (path or "vnc.html").lstrip("/")
    upstream_url = f"http://{host}:{port}/{clean_path}"
    if request.url.query:
        upstream_url = f"{upstream_url}?{request.url.query}"

    forward_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in _HOP_BY_HOP_HEADERS and k.lower() not in {"host", "cookie", "authorization"}
    }

    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False, follow_redirects=False) as client:
            upstream_resp = await client.request(
                request.method,
                upstream_url,
                headers=forward_headers,
            )
    except httpx.RequestError as exc:
        raise ApiError(
            status_code=503,
            code="NOVNC_UNAVAILABLE",
            message=f"本地或容器内部 noVNC 桌面服务 (127.0.0.1:{port}) 未运行：{exc}",
        ) from exc

    resp_headers = {
        k: v
        for k, v in upstream_resp.headers.items()
        if k.lower() not in _HOP_BY_HOP_HEADERS
    }
    return Response(
        content=upstream_resp.content,
        status_code=upstream_resp.status_code,
        headers=resp_headers,
        media_type=upstream_resp.headers.get("content-type"),
    )


@router.websocket("/novnc/{path:path}")
async def proxy_novnc_websocket(
    websocket: WebSocket,
    path: str = "websockify",
) -> None:
    """Admin-authenticated WebSocket reverse proxy forwarding noVNC RFB stream to `ws://127.0.0.1:6080`."""
    username = await authenticate_connection(websocket)
    if not username:
        await websocket.close(code=1008, reason="Unauthorized")
        return

    cfg = get_app_settings(websocket)
    host = (cfg.NOVNC_HOST or "127.0.0.1").strip()
    if host not in _ALLOWED_LOOPBACK_NOVNC_HOSTS:
        await websocket.close(code=1011, reason="Unsafe upstream host")
        return
    port = int(cfg.NOVNC_PORT)

    clean_path = (path or "websockify").lstrip("/")
    upstream_ws_url = f"ws://{host}:{port}/{clean_path}"
    if websocket.url.query:
        upstream_ws_url = f"{upstream_ws_url}?{websocket.url.query}"

    requested_subprotocols = [
        proto.strip()
        for proto in (websocket.headers.get("sec-websocket-protocol") or "").split(",")
        if proto.strip()
    ]

    try:
        ws_kwargs: dict[str, Any] = {"open_timeout": 5.0}
        if requested_subprotocols:
            ws_kwargs["subprotocols"] = requested_subprotocols

        async with websockets.connect(upstream_ws_url, **ws_kwargs) as upstream_ws:
            negotiated_subproto = upstream_ws.subprotocol
            await websocket.accept(subprotocol=negotiated_subproto)

            async def _client_to_upstream() -> None:
                try:
                    while True:
                        msg = await websocket.receive()
                        msg_type = msg.get("type")
                        if msg_type == "websocket.disconnect":
                            break
                        if msg.get("bytes") is not None:
                            await upstream_ws.send(msg["bytes"])
                        elif msg.get("text") is not None:
                            await upstream_ws.send(msg["text"])
                except WebSocketDisconnect:
                    pass

            async def _upstream_to_client() -> None:
                try:
                    async for frame in upstream_ws:
                        if isinstance(frame, bytes):
                            await websocket.send_bytes(frame)
                        else:
                            await websocket.send_text(str(frame))
                except websockets.ConnectionClosed:
                    pass

            tasks = [
                asyncio.create_task(_client_to_upstream()),
                asyncio.create_task(_upstream_to_client()),
            ]
            _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for p_task in pending:
                p_task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    except Exception as exc:
        logger.debug("noVNC WebSocket proxy terminated: %s", exc)
        try:
            await websocket.close(code=1011, reason="noVNC upstream unavailable")
        except Exception:
            pass
