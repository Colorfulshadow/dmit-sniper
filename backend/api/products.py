"""Dashboard, Special PID Pool, Instant Direct Probe, and Frontier Sniffer REST endpoints."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import (
    ApiError,
    get_app_settings,
    get_browser,
    get_db,
    get_db_manager,
    get_event_bus,
    get_scheduler,
    get_secret_manager,
    get_session_guard,
    require_admin,
)
from backend.core.security import SecretManager
from backend.infra.db.repositories import (
    BrowserSessionRepository,
    EventRepository,
    OrderRepository,
    PidWatchRuleRepository,
    ProductRepository,
    SystemSettingsRepository,
)
from backend.services.scheduler import TieredScheduler
from backend.services.session_guard import SessionGuard

router = APIRouter(prefix="/api/v1", tags=["products"])


class BatchAddProductsPayload(BaseModel):
    pids: list[int] = Field(..., min_length=1, max_length=200)
    is_special: bool = True
    probe_tier: Literal["snipe", "watchlist", "frontier", "catalog"] = "watchlist"
    probe_now: bool = False


class UpdateProductPayload(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    is_special: bool | None = None
    probe_tier: Literal["snipe", "watchlist", "frontier", "catalog"] | None = None
    stock_status: str | None = None


class FrontierScanPayload(BaseModel):
    start_pid: int = Field(..., ge=1)
    end_pid: int = Field(..., ge=1)


class WatchProductPayload(BaseModel):
    channels: list[str] | None = Field(default=None)
    probe_now: bool = False


def _resolve_or_build_scheduler(request: Request) -> TieredScheduler:
    sched = get_scheduler(request)
    if isinstance(sched, TieredScheduler):
        return sched

    cfg = get_app_settings(request)
    db_mgr = get_db_manager(request)
    browser = get_browser(request)
    bus = get_event_bus(request)
    guard = get_session_guard(request)
    if not isinstance(guard, SessionGuard):
        guard = SessionGuard(db_mgr, browser, bus, cfg)
        request.app.state.session_guard = guard

    checkout = getattr(request.app.state, "checkout", None)
    dispatcher = getattr(checkout, "enqueue_snipe", None) if checkout is not None else None
    sched = TieredScheduler(
        db=db_mgr,
        browser=browser,
        event_bus=bus,
        session_guard=guard,
        settings=cfg,
        snipe_dispatcher=dispatcher,
        backoff_scale=0.0,
    )
    request.app.state.scheduler = sched
    return sched


@router.get("/dashboard")
async def get_dashboard(
    request: Request,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    secret_manager: SecretManager = Depends(get_secret_manager),
) -> dict[str, Any]:
    cfg = get_app_settings(request)
    guard = get_session_guard(request)
    if isinstance(guard, SessionGuard):
        browser_dto = await guard.get_status(session)
    else:
        tmp_guard = SessionGuard(
            get_db_manager(request),
            getattr(request.app.state, "browser", None),  # type: ignore[arg-type]
            get_event_bus(request),
            cfg,
        )
        state_row = await BrowserSessionRepository(session).get_state()
        browser_dto = tmp_guard.format_browser_status(state_row)

    sched = get_scheduler(request)
    if isinstance(sched, TieredScheduler):
        scheduler_dto = await sched.get_scheduler_status(session)
    else:
        tmp_sched = _resolve_or_build_scheduler(request)
        scheduler_dto = await tmp_sched.get_scheduler_status(session)

    settings_repo = SystemSettingsRepository(session, secret_manager)
    live_orders_enabled = await settings_repo.get_bool(
        "ENABLE_LIVE_ORDERS",
        cfg.ENABLE_LIVE_ORDERS,
    )
    daily_limit = await settings_repo.get_int(
        "GLOBAL_DAILY_ORDER_LIMIT",
        cfg.GLOBAL_DAILY_ORDER_LIMIT,
    )
    daily_used = await OrderRepository(session).count_recent_auto_orders()

    events = await EventRepository(session).list_events(limit=20)
    return {
        "browser": browser_dto,
        "scheduler": scheduler_dto,
        "limits": {
            "live_orders_enabled": live_orders_enabled,
            "global_daily_order_limit": daily_limit,
            "daily_auto_orders_used": daily_used,
            "daily_auto_orders_remaining": max(0, daily_limit - daily_used),
        },
        "recent_events": [e.to_dict(include_deliveries=True) for e in events],
    }


@router.get("/products")
async def list_products(
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    is_special: bool | None = Query(default=None),
    stock_status: str | None = Query(default=None),
    region_code: str | None = Query(default=None),
    line_tier: str | None = Query(default=None),
    min_score: int | None = Query(default=None, ge=0, le=100),
    q: str | None = Query(default=None),
) -> dict[str, Any]:
    repo = ProductRepository(session)
    rows = await repo.list_products(
        is_special=is_special,
        stock_status=stock_status,
        region_code=region_code,
        line_tier=line_tier,
        min_score=min_score,
        q=q,
    )
    items = [r.to_dict(include_rule=True) for r in rows]
    return {
        "items": items,
        "total": len(items),
    }


@router.post("/products/batch")
async def batch_add_products(
    payload: BatchAddProductsPayload,
    request: Request,
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    clean_pids = list(dict.fromkeys(int(p) for p in payload.pids if int(p) > 0))
    if not clean_pids:
        raise ApiError(400, "INVALID_PIDS", "请至少提供一个大于 0 的有效 PID")

    db_mgr = get_db_manager(request)
    async with db_mgr.session() as session:
        repo = ProductRepository(session)
        created = await repo.batch_add_pids(
            clean_pids,
            is_special=payload.is_special,
            probe_tier=payload.probe_tier,
            discovery_source="manual",
        )
        items = [p.to_dict(include_rule=True) for p in created]

    if payload.probe_now:
        sched = _resolve_or_build_scheduler(request)
        if len(clean_pids) <= 5:
            refreshed: list[dict[str, Any]] = []
            for pid in clean_pids:
                if sched.session_guard.is_circuit_open:
                    break
                res = await sched.probe_single_pid(
                    pid,
                    priority=1,
                    discovery_source="manual",
                    evaluate_rules=True,
                    is_special=payload.is_special,
                )
                if isinstance(res.get("product"), dict):
                    refreshed.append(res["product"])
                if res.get("state") == "gated":
                    break
            if refreshed:
                refreshed_by_pid = {
                    int(prod["pid"]): prod for prod in refreshed if "pid" in prod
                }
                items = [
                    refreshed_by_pid.get(int(item["pid"]), item) for item in items
                ]
        else:
            async def _bg_probe(target_pids: list[int]) -> None:
                for p in target_pids:
                    if sched.paused:
                        break
                    res = await sched.probe_single_pid(
                        p,
                        priority=5,
                        discovery_source="manual",
                        evaluate_rules=True,
                        is_special=payload.is_special,
                    )
                    if res.get("state") == "gated":
                        break
                    await sched.sleep_inter_pid()

            asyncio.create_task(_bg_probe(clean_pids))

    return {
        "items": items,
        "added": len(items),
        "total": len(items),
    }


@router.post("/products/{pid}/probe")
async def probe_product_now(
    pid: int,
    request: Request,
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    if pid <= 0:
        raise ApiError(400, "INVALID_PID", "商品 PID 必须为正整数")

    sched = _resolve_or_build_scheduler(request)
    res = await sched.probe_single_pid(
        pid,
        priority=1,
        discovery_source="manual",
        evaluate_rules=True,
        lane="manual",
    )
    prod_dict = res.get("product")
    if isinstance(prod_dict, dict):
        return {
            **prod_dict,
            "seq": res.get("seq"),
            "lane": res.get("lane"),
            "lane_label": res.get("lane_label"),
            "state": res["state"],
            "elapsed_ms": res["elapsed_ms"],
            "probed_at": res["probed_at"],
            "probed": res["probed"],
            "product": prod_dict,
        }
    return res


@router.post("/products/{pid}/watch")
async def watch_product(
    pid: int,
    request: Request,
    payload: WatchProductPayload | None = Body(default=None),
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    """1-click high-frequency watch: promotes PID to `snipe` Fast Lane and arms restock notification rule."""
    if pid <= 0:
        raise ApiError(400, "INVALID_PID", "商品 PID 必须为正整数")

    req_channels = (
        list(dict.fromkeys(str(ch).strip() for ch in payload.channels if str(ch).strip()))
        if (payload is not None and payload.channels is not None)
        else None
    )
    probe_now = bool(payload.probe_now) if payload is not None else False

    db_mgr = get_db_manager(request)
    async with db_mgr.session() as session:
        p_repo = ProductRepository(session)
        r_repo = PidWatchRuleRepository(session)

        existing_prod = await p_repo.get_by_pid(pid)
        if existing_prod is None:
            product = await p_repo.upsert_product(
                pid,
                name=f"DMIT PID {pid}",
                is_special=True,
                probe_tier="snipe",
                discovery_source="manual",
            )
        else:
            product = await p_repo.upsert_product(
                pid,
                probe_tier="snipe",
            )

        existing_rule = await r_repo.get_by_pid(pid)
        if (
            existing_rule is not None
            and existing_rule.status == "armed"
            and existing_rule.mode in ("auto_buy", "dry_run")
        ):
            preserved_cycles = json.loads(
                existing_rule.preferred_cycles_json
                or '["annually","biennially","semiannually","quarterly"]'
            )
            preserved_opts = json.loads(existing_rule.custom_options_json or "{}")
            preserved_channels = (
                req_channels
                if req_channels is not None
                else json.loads(
                    existing_rule.channels_json or '["telegram","bark","webhook"]'
                )
            )
            rule = await r_repo.upsert_rule(
                pid,
                mode=existing_rule.mode,
                status="armed",
                preferred_cycles=preserved_cycles,
                max_order_usd=existing_rule.max_order_usd,
                expected_name=existing_rule.expected_name,
                payment_policy=existing_rule.payment_policy,
                custom_options=preserved_opts,
                channels=preserved_channels or ["telegram", "bark", "webhook"],
            )
        else:
            preserved_cycles = (
                json.loads(
                    existing_rule.preferred_cycles_json
                    or '["annually","biennially","semiannually","quarterly"]'
                )
                if existing_rule is not None
                else None
            )
            preserved_opts = (
                json.loads(existing_rule.custom_options_json or "{}")
                if existing_rule is not None
                else None
            )
            rule = await r_repo.upsert_rule(
                pid,
                mode="watch_only",
                status="armed",
                preferred_cycles=preserved_cycles,
                max_order_usd=(
                    existing_rule.max_order_usd if existing_rule is not None else None
                ),
                expected_name=(
                    existing_rule.expected_name if existing_rule is not None else ""
                ),
                payment_policy=(
                    existing_rule.payment_policy
                    if existing_rule is not None
                    else "credit_or_manual"
                ),
                custom_options=preserved_opts,
                channels=(
                    req_channels
                    if req_channels is not None
                    else ["telegram", "bark", "webhook"]
                ),
            )

        rule_dict = rule.to_dict()
        prod_dict = product.to_dict(include_rule=False)
        prod_dict["pid_rule"] = rule_dict

    if probe_now:
        sched = _resolve_or_build_scheduler(request)
        res = await sched.probe_single_pid(
            pid,
            priority=1,
            discovery_source="manual",
            evaluate_rules=True,
            lane="manual",
        )
        if isinstance(res.get("product"), dict):
            prod_dict = dict(res["product"])
            prod_dict["pid_rule"] = prod_dict.get("pid_rule") or rule_dict

    bus = get_event_bus(request)
    await bus.publish(
        "product.stock_changed",
        {
            "pid": pid,
            "old_status": prod_dict.get("stock_status"),
            "new_status": prod_dict.get("stock_status"),
            "stock_status": prod_dict.get("stock_status"),
            "watching": True,
            "product": prod_dict,
        },
    )
    return {
        "ok": True,
        "watching": True,
        "product": prod_dict,
        "pid_rule": rule_dict,
    }


@router.delete("/products/{pid}/watch")
async def unwatch_product(
    pid: int,
    request: Request,
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    """1-click cancel high-frequency watch: deletes `pid_watch_rule` and demotes `probe_tier` from `snipe`."""
    if pid <= 0:
        raise ApiError(400, "INVALID_PID", "商品 PID 必须为正整数")

    db_mgr = get_db_manager(request)
    prod_dict: dict[str, Any] | None = None
    async with db_mgr.session() as session:
        p_repo = ProductRepository(session)
        r_repo = PidWatchRuleRepository(session)

        await r_repo.delete_by_pid(pid)
        product = await p_repo.get_by_pid(pid)
        if product is not None:
            demoted_tier = "watchlist" if product.is_special else "catalog"
            if product.probe_tier != demoted_tier:
                product = await p_repo.upsert_product(
                    pid,
                    probe_tier=demoted_tier,
                )
            prod_dict = product.to_dict(include_rule=False)
            prod_dict["pid_rule"] = None

    if prod_dict is not None:
        bus = get_event_bus(request)
        await bus.publish(
            "product.stock_changed",
            {
                "pid": pid,
                "old_status": prod_dict.get("stock_status"),
                "new_status": prod_dict.get("stock_status"),
                "stock_status": prod_dict.get("stock_status"),
                "watching": False,
                "product": prod_dict,
            },
        )

    return {
        "ok": True,
        "watching": False,
        "product": prod_dict,
    }


@router.get("/probes/recent")
async def list_recent_probes(
    request: Request,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    """Return real-time 'who was probed' ring buffer (newest first), with DB fallback hydration after startup."""
    sched = _resolve_or_build_scheduler(request)
    items = await sched.get_recent_probes(limit=limit, session=session)
    return {
        "items": items,
        "total": len(items),
    }


@router.patch("/products/{pid}")
async def update_product(
    pid: int,
    payload: UpdateProductPayload,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    repo = ProductRepository(session)
    existing = await repo.get_by_pid(pid)
    if existing is None:
        raise ApiError(404, "PRODUCT_NOT_FOUND", f"未找到 PID #{pid}")

    updated = await repo.upsert_product(
        pid,
        name=payload.name,
        is_special=payload.is_special,
        probe_tier=payload.probe_tier,
        stock_status=payload.stock_status,
    )
    return updated.to_dict(include_rule=True)


@router.delete("/products/{pid}")
async def delete_product(
    pid: int,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    repo = ProductRepository(session)
    deleted = await repo.delete_product(pid)
    if not deleted:
        raise ApiError(404, "PRODUCT_NOT_FOUND", f"未找到 PID #{pid}")
    return {"deleted": True, "pid": pid}


@router.get("/frontier")
async def get_frontier_status(
    request: Request,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    sched = _resolve_or_build_scheduler(request)
    return await sched.frontier_explorer.get_status_dto(session)


@router.post("/frontier/scan")
async def scan_frontier_range(
    payload: FrontierScanPayload,
    request: Request,
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    if payload.end_pid < payload.start_pid:
        raise ApiError(400, "INVALID_RANGE", "结束 PID 不能小于起始 PID")
    span = payload.end_pid - payload.start_pid + 1
    if span > 50:
        raise ApiError(
            400,
            "RANGE_TOO_LARGE",
            f"单次区间嗅探最多允许 50 个连号 PID（当前请求 {span} 个）",
        )

    sched = _resolve_or_build_scheduler(request)
    scan_summary = await sched.frontier_explorer.scan_range(
        payload.start_pid,
        payload.end_pid,
    )
    frontier_dto = await sched.frontier_explorer.get_status_dto()
    return {
        **frontier_dto,
        **scan_summary,
    }


@router.get("/scheduler/status")
async def get_scheduler_status_endpoint(
    request: Request,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Read current scheduler polling state, including manual `user_paused` vs CF `gate_paused`."""
    sched = _resolve_or_build_scheduler(request)
    return await sched.get_scheduler_status(session)


@router.post("/scheduler/pause")
async def pause_scheduler_endpoint(
    request: Request,
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    """Pause all automated background DMIT polling & frontier exploration while preserving rules."""
    sched = _resolve_or_build_scheduler(request)
    dto = await sched.set_user_paused(True, persist=True, emit_event=True, source="web")
    return {
        "ok": True,
        **dto,
        "scheduler": dto,
    }


@router.post("/scheduler/resume")
async def resume_scheduler_endpoint(
    request: Request,
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    """Resume automated background DMIT polling & frontier exploration."""
    sched = _resolve_or_build_scheduler(request)
    dto = await sched.set_user_paused(False, persist=True, emit_event=True, source="web")
    return {
        "ok": True,
        **dto,
        "scheduler": dto,
    }
