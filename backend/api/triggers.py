"""Token-authenticated inbound Webhook snipe/probe trigger endpoint (03-数据与接口.md §3.2, Q-03)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from backend.api.deps import (
    ApiError,
    get_app_settings,
    get_browser,
    get_checkout,
    get_db_manager,
    get_event_bus,
    get_scheduler,
    get_secret_manager,
    require_trigger_token,
)
from backend.core.events import AsyncEventBus
from backend.core.security import SecretManager
from backend.domain.parser import classify_pid_page, extract_pids_from_announcement
from backend.domain.valuation import (
    detect_line_tier,
    detect_region,
    parse_hardware,
    score_product,
)
from backend.infra.browser.adapter import PRIORITY_INTERACTIVE
from backend.infra.db import (
    EventRepository,
    PidWatchRuleRepository,
    ProductRepository,
)
from backend.services.checkout import CheckoutOrchestrator

router = APIRouter(prefix="/api/v1/triggers", tags=["triggers"])

_CENT = Decimal("0.01")


class InboundSnipeTriggerRequest(BaseModel):
    pid: int | None = None
    url: str | None = None
    action: Literal["watch_only", "dry_run", "auto_buy"] = "auto_buy"
    max_order_usd: str | float | Decimal | None = None
    preferred_cycles: list[str] = Field(
        default_factory=lambda: ["annually", "biennially", "semiannually", "quarterly"]
    )
    payment_policy: Literal["credit_or_manual", "manual_invoice", "credit_only"] = (
        "credit_or_manual"
    )
    expected_name: str = ""
    custom_options: dict[str, str] = Field(default_factory=dict)
    channels: list[str] = Field(
        default_factory=lambda: ["telegram", "bark", "webhook"]
    )


def _resolve_pid_from_payload(payload: InboundSnipeTriggerRequest) -> int:
    if payload.pid is not None and payload.pid > 0:
        return int(payload.pid)
    if payload.url:
        extracted = extract_pids_from_announcement(payload.url)
        if extracted:
            return extracted[0]
    raise ApiError(
        422,
        "INVALID_PID",
        "必须提供正整数 pid 或包含 pid= 参数的 DMIT 购买链接 url",
    )


def _parse_budget(val: str | float | Decimal | None) -> Decimal | None:
    if val is None or str(val).strip() == "":
        return None
    try:
        dec = Decimal(str(val).strip()).quantize(_CENT, rounding=ROUND_HALF_UP)
        return dec if dec > Decimal("0.00") else None
    except (InvalidOperation, ValueError) as exc:
        raise ApiError(
            422,
            "INVALID_MAX_ORDER_USD",
            f"无效的预算金额 max_order_usd: {val!r}",
        ) from exc


async def _probe_pid_direct(
    request: Request,
    pid: int,
    *,
    evaluate_rules: bool = False,
) -> dict[str, Any]:
    scheduler = get_scheduler(request)
    probe_fn = getattr(scheduler, "probe_single_pid", None)
    if callable(probe_fn):
        res = await probe_fn(
            pid,
            priority=PRIORITY_INTERACTIVE,
            discovery_source="manual",
            evaluate_rules=evaluate_rules,
        )
        if isinstance(res, dict):
            return res

    browser = get_browser(request)
    cfg = get_app_settings(request)
    base_url = getattr(browser, "dmit_base_url", None) or cfg.DMIT_BASE_URL.rstrip("/")
    target_url = f"{base_url}/cart.php?a=add&pid={pid}&language=english"
    snap = await browser.fetch_page(target_url, priority=PRIORITY_INTERACTIVE)
    probed = classify_pid_page(pid, snap)

    cycles_dict = {k: q.to_dict() for k, q in probed.cycles.items()}
    min_annual: float | None = None
    best_cycle: str | None = None
    if probed.cycles:
        best_q = min(probed.cycles.values(), key=lambda q: q.annual_usd)
        min_annual = float(best_q.annual_usd)
        best_cycle = best_q.cycle

    name = probed.name
    region = detect_region(name or "", probed.raw_specs)
    tier = detect_line_tier(name or "", probed.raw_specs)
    hw = parse_hardware(f"{name or ''} {probed.raw_specs}")
    val_score: int | None = None
    val_grade: str | None = None
    if min_annual is not None and min_annual > 0:
        vres = score_product(
            name=name or f"DMIT PID {pid}",
            raw_specs=probed.raw_specs,
            annual_usd=Decimal(str(min_annual)),
            region_code=region,
            line_tier=tier,
            hardware=hw,
        )
        val_score = vres.value_score
        val_grade = vres.value_grade

    now_ts = int(time.time())
    db_mgr = get_db_manager(request)
    async with db_mgr.session() as session:
        product = await ProductRepository(session).upsert_product(
            pid,
            name=name,
            is_special=True,
            stock_status=probed.state,
            region_code=region if region != "OTHER" or name else None,
            line_tier=tier if tier != "other" or name else None,
            cpu_cores=hw.cpu_cores or None,
            ram_gb=hw.ram_gb or None,
            disk_gb=hw.disk_gb or None,
            traffic_gb=hw.traffic_gb or None,
            port_gbps=hw.port_gbps or None,
            raw_specs=probed.raw_specs or None,
            cycles=cycles_dict if cycles_dict else None,
            options={
                k: [[v, lbl] for v, lbl in opts]
                for k, opts in probed.config_options.items()
            }
            if probed.config_options
            else None,
            min_annual_usd=min_annual,
            best_cycle=best_cycle,
            value_score=val_score,
            value_grade=val_grade,
            last_probed_at=now_ts,
            last_probe_ms=snap.elapsed_ms,
            last_in_stock_at=now_ts if probed.state == "in_stock" else None,
        )
        prod_dict = product.to_dict()

    bus = get_event_bus(request)
    await bus.publish(
        "probe.completed",
        {
            "pid": pid,
            "stock_status": probed.state,
            "elapsed_ms": snap.elapsed_ms,
            "product": prod_dict,
        },
    )
    return prod_dict


@router.post("/snipe")
async def inbound_trigger_snipe(
    payload: InboundSnipeTriggerRequest,
    request: Request,
    _verified: None = Depends(require_trigger_token),
    secret_manager: SecretManager = Depends(get_secret_manager),
    event_bus: AsyncEventBus = Depends(get_event_bus),
) -> dict[str, Any]:
    """Trigger immediate nodriver direct probe or budgeted snipe order via X-Trigger-Token."""
    pid = _resolve_pid_from_payload(payload)
    budget_dec = _parse_budget(payload.max_order_usd)
    db_mgr = get_db_manager(request)
    cfg = get_app_settings(request)

    # Safety rule (03-数据与接口.md §3.2): omitting max_order_usd defaults to watch_only probe + notification
    effective_action: Literal["watch_only", "dry_run", "auto_buy"] = (
        "watch_only"
        if (payload.action == "watch_only" or budget_dec is None)
        else payload.action
    )

    async with db_mgr.session() as session:
        await ProductRepository(session).upsert_product(
            pid,
            name=payload.expected_name or None,
            is_special=True,
            probe_tier="watchlist" if effective_action == "watch_only" else "snipe",
            discovery_source="manual",
        )
        await PidWatchRuleRepository(session).upsert_rule(
            pid,
            mode=effective_action,
            status="armed",
            preferred_cycles=payload.preferred_cycles,
            max_order_usd=str(budget_dec) if budget_dec is not None else None,
            expected_name=payload.expected_name,
            payment_policy=payload.payment_policy,
            custom_options=payload.custom_options,
            channels=payload.channels,
        )

    probed_product = await _probe_pid_direct(request, pid, evaluate_rules=False)
    stock_status = str(probed_product.get("stock_status") or "unknown")

    if effective_action == "watch_only":
        buy_url = f"https://www.dmit.io/cart.php?a=add&pid={pid}&language=english"
        async with db_mgr.session() as session:
            evt = await EventRepository(session).create_event(
                kind="restock" if stock_status == "in_stock" else "system",
                severity="success" if stock_status == "in_stock" else "info",
                pid=pid,
                title=f"入站触发即时探测 · {probed_product.get('name')} (PID #{pid})",
                message=(
                    f"实时探测状态: {stock_status} · 性价比评分: {probed_product.get('value_score') or 0} "
                    f"({probed_product.get('value_grade') or '-'})，已加入高频补货盯盘池。"
                ),
                action_url=buy_url,
                channels=payload.channels,
            )
            evt_dict = evt.to_dict()
        await event_bus.publish("event.created", evt_dict)
        return {
            "ok": True,
            "pid": pid,
            "effective_action": "watch_only",
            "stock_status": stock_status,
            "product": probed_product,
            "order": None,
        }

    # Execute dry_run or auto_buy checkout when in_stock
    order_dict: dict[str, Any] | None = None
    if stock_status == "in_stock":
        checkout: CheckoutOrchestrator | None = get_checkout(request)
        if checkout is None:
            checkout = CheckoutOrchestrator(
                db=db_mgr,
                browser=get_browser(request),
                settings=cfg,
                secret_manager=secret_manager,
                event_bus=event_bus,
            )
        order = await checkout.enqueue_snipe(
            pid=pid,
            mode=effective_action,
            trigger_source="webhook_trigger",
            preferred_cycles=payload.preferred_cycles,
            max_order_usd=budget_dec,
            expected_name=payload.expected_name or None,
            payment_policy=payload.payment_policy,
            custom_options=payload.custom_options,
            channels=payload.channels,
        )
        if order is not None:
            order_dict = order.to_dict()

    return {
        "ok": True,
        "pid": pid,
        "effective_action": effective_action,
        "stock_status": stock_status,
        "product": probed_product,
        "order": order_dict,
    }
