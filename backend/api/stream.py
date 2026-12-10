"""SSE real-time incremental stream (`GET /api/v1/stream`) and read-only RSS 2.0 feed (`GET /feed.xml`)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from email.utils import formatdate
import json
import time
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import (
    ApiError,
    get_app_settings,
    get_db,
    get_event_bus,
    get_scheduler,
    get_secret_manager,
    require_admin,
)
from backend.core.events import AsyncEventBus
from backend.core.security import SecretManager, verify_constant_time_token
from backend.infra.db.repositories import EventRepository, SystemSettingsRepository

router = APIRouter(tags=["stream"])


@router.get("/api/v1/stream")
async def sse_stream(
    request: Request,
    _admin: str = Depends(require_admin),
    event_bus: AsyncEventBus = Depends(get_event_bus),
    max_events: int | None = Query(default=None, ge=1),
) -> StreamingResponse:
    scheduler = get_scheduler(request)

    async def _event_generator() -> AsyncIterator[str]:
        emitted = 0
        now_ts = int(time.time())
        initial_hb = {
            "ts": now_ts,
            "paused": bool(getattr(scheduler, "paused", False)) if scheduler else False,
            "user_paused": bool(getattr(scheduler, "user_paused", False)) if scheduler else False,
            "gate_paused": bool(getattr(scheduler, "gate_paused", False)) if scheduler else False,
            "next_snipe_poll_at": (
                getattr(scheduler, "next_snipe_poll_at", None) if scheduler else None
            ),
        }
        yield ": connected\n\n"
        yield f"id: 0\nevent: heartbeat\ndata: {json.dumps(initial_hb, separators=(',', ':'))}\n\n"
        emitted += 1
        if max_events is not None and emitted >= max_events:
            return

        async with event_bus.subscribe() as queue:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    evt = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield evt.format_sse()
                    emitted += 1
                    if max_events is not None and emitted >= max_events:
                        break
                except TimeoutError:
                    if await request.is_disconnected():
                        break
                    hb_ts = int(time.time())
                    hb_payload = {
                        "ts": hb_ts,
                        "paused": bool(getattr(scheduler, "paused", False)) if scheduler else False,
                        "user_paused": bool(getattr(scheduler, "user_paused", False)) if scheduler else False,
                        "gate_paused": bool(getattr(scheduler, "gate_paused", False)) if scheduler else False,
                        "next_snipe_poll_at": (
                            getattr(scheduler, "next_snipe_poll_at", None) if scheduler else None
                        ),
                    }
                    yield (
                        f"event: heartbeat\n"
                        f"data: {json.dumps(hb_payload, separators=(',', ':'))}\n\n"
                    )
                    emitted += 1
                    if max_events is not None and emitted >= max_events:
                        break
                except asyncio.CancelledError:
                    break

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/feed.xml")
async def rss_feed(
    request: Request,
    token: str = Query(default=""),
    session: AsyncSession = Depends(get_db),
    secret_manager: SecretManager = Depends(get_secret_manager),
) -> Response:
    settings_repo = SystemSettingsRepository(session, secret_manager)
    expected_token = await settings_repo.get_feed_token()

    if not expected_token or not verify_constant_time_token(token, expected_token):
        raise ApiError(
            status_code=401,
            code="INVALID_FEED_TOKEN",
            message="RSS 订阅源只读令牌无效或缺失",
        )

    cfg = get_app_settings(request)
    base_url = cfg.DMIT_BASE_URL.rstrip("/")
    events = await EventRepository(session).list_events(limit=50)

    now_rfc = formatdate(time.time(), usegmt=True)
    items_xml: list[str] = []
    for evt in events:
        title = xml_escape(evt.title or f"DMIT Event #{evt.id}")
        desc = xml_escape(evt.message or evt.title or "")
        link = xml_escape(
            evt.action_url
            or (f"{base_url}/cart.php?a=add&pid={evt.pid}&language=english" if evt.pid else base_url)
        )
        pub_date = formatdate(float(evt.ts), usegmt=True)
        category = xml_escape(evt.kind or "system")
        items_xml.append(
            "    <item>\n"
            f"      <guid isPermaLink=\"false\">dmit-sniper-event-{evt.id}</guid>\n"
            f"      <title>{title}</title>\n"
            f"      <link>{link}</link>\n"
            f"      <category>{category}</category>\n"
            f"      <description>{desc}</description>\n"
            f"      <pubDate>{pub_date}</pubDate>\n"
            "    </item>"
        )

    rss_doc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        "    <title>DMIT Special PID Monitor &amp; Sniper Feed</title>\n"
        f"    <link>{xml_escape(base_url)}</link>\n"
        "    <description>Real-time DMIT special restock, new PID discovery, and snipe alerts</description>\n"
        f"    <lastBuildDate>{now_rfc}</lastBuildDate>\n"
        + ("\n".join(items_xml) + "\n" if items_xml else "")
        + "  </channel>\n"
        "</rss>\n"
    )
    return Response(
        content=rss_doc,
        media_type="application/rss+xml; charset=utf-8",
    )
