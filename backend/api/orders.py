"""Orders, manual review reset, and real-time events + delivery receipts REST endpoints."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import (
    ApiError,
    get_db,
    get_event_bus,
    get_secret_manager,
    require_admin,
)
from backend.core.events import AsyncEventBus
from backend.core.security import SecretManager
from backend.infra.db import (
    EventRepository,
    OrderRepository,
    PidWatchRuleRepository,
    SystemSettingsRepository,
    ValueSnipeRuleRepository,
)

router = APIRouter(prefix="/api/v1", tags=["orders", "events"])


@router.get("/orders")
async def list_orders(
    pid: int | None = Query(default=None),
    status: str | None = Query(default=None),
    mode: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Paginated list of automated snipe and dry-run checkout execution records."""
    repo = OrderRepository(session)
    items, total = await repo.list_orders(
        pid=pid,
        status=status,
        mode=mode,
        limit=limit,
        offset=offset,
    )
    return {
        "items": [order.to_dict() for order in items],
        "total": total,
    }


@router.post("/orders/{order_id}/reset")
async def reset_order_and_rule(
    order_id: int,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    event_bus: AsyncEventBus = Depends(get_event_bus),
) -> dict[str, Any]:
    """Acknowledge a needs_review or completed order and re-arm its associated rule."""
    order_repo = OrderRepository(session)
    order = await order_repo.get_by_id(order_id)
    if order is None:
        raise ApiError(404, "ORDER_NOT_FOUND", f"未找到订单 #{order_id}")

    now = int(time.time())
    if order.status == "needs_review":
        note = (
            f"{order.error_detail} [已由管理员人工核实重置]"
            if order.error_detail
            else "已由管理员人工核实重置"
        )
        await order_repo.update_order_status(
            order.id,
            "failed",
            error_detail=note,
            finished_at=order.finished_at or now,
        )

    rearmed_rule: dict[str, Any] | None = None
    pid_rule_repo = PidWatchRuleRepository(session)
    val_rule_repo = ValueSnipeRuleRepository(session)

    pid_rule = (
        await pid_rule_repo.get_by_id(order.trigger_rule_id)
        if (order.trigger_source == "pid_rule" and order.trigger_rule_id is not None)
        else await pid_rule_repo.get_by_pid(order.pid)
    )
    if pid_rule is not None:
        pid_rule.status = "armed"
        pid_rule.version += 1
        pid_rule.updated_at = now
        rearmed_rule = {"type": "pid_rule", "id": pid_rule.id, "status": "armed"}

    if order.trigger_source == "value_rule" and order.trigger_rule_id is not None:
        val_rule = await val_rule_repo.get_by_id(order.trigger_rule_id)
        if val_rule is not None:
            if val_rule.matched_orders_count >= val_rule.max_orders:
                val_rule.matched_orders_count = max(0, val_rule.max_orders - 1)
            val_rule.status = "armed"
            val_rule.version += 1
            val_rule.updated_at = now
            rearmed_rule = {"type": "value_rule", "id": val_rule.id, "status": "armed"}

    evt = await EventRepository(session).create_event(
        kind="system",
        severity="info",
        pid=order.pid,
        order_id=order.id,
        title=f"管理员已核实重置订单 #{order.id} (PID #{order.pid})",
        message="关联监控与自动抢购规则已恢复至 armed 待命状态。",
    )
    await session.flush()
    order_dict = order.to_dict()
    evt_dict = evt.to_dict()

    await event_bus.publish("order.updated", order_dict)
    await event_bus.publish("event.created", evt_dict)

    return {
        "ok": True,
        "order": order_dict,
        "rearmed_rule": rearmed_rule,
    }


@router.get("/events")
async def list_events(
    kind: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    pid: int | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    secret_manager: SecretManager = Depends(get_secret_manager),
) -> dict[str, Any]:
    """List operational events with per-channel delivery audit statuses and RSS feed path."""
    events = await EventRepository(session).list_events(
        kind=kind,
        severity=severity,
        pid=pid,
        limit=limit,
        offset=offset,
    )
    feed_token = await SystemSettingsRepository(
        session, secret_manager
    ).get_feed_token()
    rss_path = f"/feed.xml?token={feed_token}" if feed_token else "/feed.xml"

    return {
        "items": [evt.to_dict(include_deliveries=True) for evt in events],
        "rss_feed_path": rss_path,
    }
