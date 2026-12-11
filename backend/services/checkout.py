"""WHMCS automated sniping & checkout state machine with financial safety guards (REQ-09, REQ-10)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging
import secrets
import time
from typing import Any, Literal
from urllib.parse import urljoin
import uuid

from backend.config import Settings
from backend.core.events import AsyncEventBus
from backend.core.security import SecretManager
from backend.core.types import BrowserDriverAdapter, RawPageSnapshot
from backend.domain.parser import (
    classify_pid_page,
    extract_latest_unpaid_invoice_id,
    extract_product_title,
    extract_visible_validation_error,
    match_gateway_preference,
    parse_cart_view,
    parse_checkout_page,
    parse_order_confirmation,
)
from backend.infra.db import (
    BrowserSessionRepository,
    DatabaseManager,
    DuplicateActiveOrderError,
    EventRepository,
    OrderModel,
    OrderRepository,
    PidWatchRuleModel,
    PidWatchRuleRepository,
    ProductRepository,
    SystemSettingsRepository,
    ValueSnipeRuleModel,
    ValueSnipeRuleRepository,
)

logger = logging.getLogger(__name__)

_CENT = Decimal("0.01")
_DEFAULT_CYCLE_ORDER: tuple[str, ...] = (
    "annually",
    "biennially",
    "semiannually",
    "quarterly",
    "monthly",
    "triennially",
)

CheckoutMode = Literal["dry_run", "auto_buy"]
TriggerSource = Literal["pid_rule", "value_rule", "tg_command", "webhook_trigger"]
PaymentPolicy = Literal["credit_or_manual", "manual_invoice", "credit_only"]


def _parse_decimal(val: Decimal | str | float | int | None) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val).strip()).quantize(_CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


class CheckoutOrchestrator:
    """Executes idempotent WHMCS dry-run and live auto-buy lock/credit orders at priority=0."""

    def __init__(
        self,
        db: DatabaseManager,
        browser: BrowserDriverAdapter,
        settings: Settings,
        secret_manager: SecretManager,
        *,
        event_bus: AsyncEventBus | None = None,
        on_gate_detected: Callable[[RawPageSnapshot, str], Awaitable[None]] | None = None,
    ) -> None:
        self.db = db
        self.browser = browser
        self.settings = settings
        self.secret_manager = secret_manager
        self.event_bus = event_bus
        self.on_gate_detected = on_gate_detected

    @property
    def dmit_base_url(self) -> str:
        browser_base = getattr(self.browser, "dmit_base_url", None)
        if isinstance(browser_base, str) and browser_base.strip():
            return browser_base.rstrip("/")
        return self.settings.DMIT_BASE_URL.rstrip("/")

    async def recover_interrupted_on_startup(self) -> list[OrderModel]:
        """Transition interrupted verifying/submitting orders & rules to needs_review (AC-10.2)."""
        recovered: list[OrderModel] = []
        created_events: list[dict[str, Any]] = []

        async with self.db.session() as session:
            order_repo = OrderRepository(session)
            pid_rule_repo = PidWatchRuleRepository(session)
            event_repo = EventRepository(session)

            recovered = await order_repo.recover_interrupted_orders()
            for order in recovered:
                rule = await pid_rule_repo.get_by_pid(order.pid)
                channels = ["telegram", "bark", "webhook"]
                if rule is not None:
                    channels = rule.to_dict().get("channels") or channels
                    if rule.status in {"queued", "verifying", "submitting"}:
                        rule.status = "needs_review"
                        rule.updated_at = int(time.time())

                evt = await event_repo.create_event(
                    kind="snipe_order",
                    severity="critical",
                    pid=order.pid,
                    order_id=order.id,
                    title=f"疑似已提交待人工核对 · PID #{order.pid}",
                    message=(
                        f"订单 #{order.id} ({order.product_name or f'PID {order.pid}'}) 在结账途中遭遇进程重启或中断，"
                        "系统已强制挂起为 needs_review（绝不自动二次提交），请前往 DMIT 客户中心核实账单后手动重置。"
                    ),
                    action_url=f"{self.dmit_base_url}/clientarea.php?action=invoices",
                    channels=channels,
                )
                created_events.append(evt.to_dict())

        if self.event_bus is not None:
            for order in recovered:
                await self.event_bus.publish("order.updated", order.to_dict())
            for evt_dict in created_events:
                await self.event_bus.publish("event.created", evt_dict)

        return recovered

    async def enqueue_snipe(
        self,
        *,
        pid: int,
        mode: CheckoutMode,
        trigger_source: TriggerSource,
        trigger_rule_id: int | None = None,
        preferred_cycles: list[str] | None = None,
        max_order_usd: Decimal | str | None = None,
        expected_name: str | None = None,
        payment_policy: PaymentPolicy = "credit_or_manual",
        custom_options: dict[str, str] | None = None,
        channels: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> OrderModel | None:
        """Validate all idempotency, live-order, budget, and 24h circuit-breaker guards, then run checkout."""
        budget_cap = _parse_decimal(max_order_usd)
        resolved_channels = (
            list(channels)
            if channels is not None
            else ["telegram", "bark", "webhook"]
        )
        resolved_cycles = (
            list(preferred_cycles)
            if preferred_cycles
            else list(_DEFAULT_CYCLE_ORDER[:4])
        )
        buy_url = f"{self.dmit_base_url}/cart.php?a=add&pid={pid}&language=english"

        if mode == "auto_buy" and (budget_cap is None or budget_cap <= Decimal("0.00")):
            logger.warning("Rejected auto_buy for PID %d without positive max_order_usd", pid)
            return None

        circuit_breaker_evt: dict[str, Any] | None = None
        order_dict_initial: dict[str, Any] | None = None
        order_id: int | None = None

        async with self.db.session() as session:
            settings_repo = SystemSettingsRepository(session, self.secret_manager)
            order_repo = OrderRepository(session)
            prod_repo = ProductRepository(session)
            pid_rule_repo = PidWatchRuleRepository(session)
            val_rule_repo = ValueSnipeRuleRepository(session)
            event_repo = EventRepository(session)

            # Ensure ProductModel row exists for foreign key integrity
            product = await prod_repo.get_by_pid(pid)
            if product is None:
                product = await prod_repo.upsert_product(
                    pid,
                    name=expected_name or f"DMIT PID {pid}",
                    is_special=True,
                    probe_tier="snipe",
                    discovery_source="manual",
                )

            # 1. Explicit idempotency key deduplication
            if idempotency_key:
                existing_by_key = await order_repo.get_by_idempotency_key(idempotency_key)
                if existing_by_key is not None:
                    return None

            # 2. Per-PID active order lock (queued/verifying/submitting/needs_review) (AC-10.1)
            if await order_repo.has_active_order_for_pid(pid):
                return None

            # 3. Per-rule max_orders & status guard (AC-10.1, Q-04)
            linked_pid_rule: PidWatchRuleModel | None = None
            linked_val_rule: ValueSnipeRuleModel | None = None

            if trigger_source == "pid_rule":
                linked_pid_rule = (
                    await pid_rule_repo.get_by_id(trigger_rule_id)
                    if trigger_rule_id is not None
                    else await pid_rule_repo.get_by_pid(pid)
                )
                if linked_pid_rule is not None:
                    if linked_pid_rule.status in {
                        "queued",
                        "verifying",
                        "submitting",
                        "completed",
                        "needs_review",
                        "paused",
                    }:
                        return None
            elif trigger_source == "value_rule" and trigger_rule_id is not None:
                linked_val_rule = await val_rule_repo.get_by_id(trigger_rule_id)
                if linked_val_rule is not None:
                    if linked_val_rule.status in {"matched", "paused"}:
                        return None
                    if linked_val_rule.matched_orders_count >= linked_val_rule.max_orders:
                        linked_val_rule.status = "matched"
                        return None

            # 4. ENABLE_LIVE_ORDERS master switch guard
            live_enabled = await settings_repo.get_bool(
                "ENABLE_LIVE_ORDERS",
                self.settings.ENABLE_LIVE_ORDERS,
            )
            if mode == "auto_buy" and not live_enabled:
                evt = await event_repo.create_event(
                    kind="snipe_order",
                    severity="warning",
                    pid=pid,
                    title=f"ENABLE_LIVE_ORDERS 未开启，已拦截 PID #{pid} 真实自动下单",
                    message=(
                        f"商品 {product.name} (PID #{pid}) 命中抢购条件，但真实下单总开关处于关闭保护状态，"
                        "本次仅发送现货提醒，未发起结账提交。"
                    ),
                    action_url=buy_url,
                    channels=resolved_channels,
                )
                circuit_breaker_evt = evt.to_dict()
                order_id = None
            else:
                # 5. Global 24h auto-buy circuit breaker (Q-04)
                if mode == "auto_buy":
                    daily_limit = await settings_repo.get_int(
                        "GLOBAL_DAILY_ORDER_LIMIT",
                        self.settings.GLOBAL_DAILY_ORDER_LIMIT,
                    )
                    used_24h = await order_repo.count_recent_auto_orders(window_seconds=86400)
                    if daily_limit <= 0 or used_24h >= daily_limit:
                        evt = await event_repo.create_event(
                            kind="snipe_order",
                            severity="warning",
                            pid=pid,
                            title=f"触发 24h 全局自动下单熔断 ({used_24h}/{daily_limit}) · PID #{pid}",
                            message=(
                                f"过去 24 小时已自动成交/挂起 {used_24h} 笔订单，达到全局限额 {daily_limit} 笔，"
                                f"已拒绝新自动下单并降级为强提醒：{product.name}。"
                            ),
                            action_url=buy_url,
                            channels=resolved_channels,
                        )
                        circuit_breaker_evt = evt.to_dict()
                        order_id = None
                    else:
                        order_id = -1  # Proceed to create order
                else:
                    order_id = -1

            if order_id == -1:
                generated_key = idempotency_key or (
                    f"{trigger_source}:{trigger_rule_id or 0}:{pid}:{uuid.uuid4().hex[:12]}"
                )
                try:
                    created = await order_repo.create_order(
                        idempotency_key=generated_key,
                        pid=pid,
                        product_name=expected_name or product.name,
                        trigger_source=trigger_source,
                        trigger_rule_id=trigger_rule_id,
                        mode=mode,
                        status="queued",
                    )
                except DuplicateActiveOrderError:
                    return None

                if linked_pid_rule is not None and mode == "auto_buy":
                    linked_pid_rule.status = "queued"
                    linked_pid_rule.updated_at = int(time.time())

                order_id = created.id
                order_dict_initial = created.to_dict()

        if circuit_breaker_evt is not None:
            if self.event_bus is not None:
                await self.event_bus.publish("event.created", circuit_breaker_evt)
            return None

        if order_id is None:
            return None

        if self.event_bus is not None and order_dict_initial is not None:
            await self.event_bus.publish("order.updated", order_dict_initial)

        return await self._execute_order(
            order_id=order_id,
            pid=pid,
            mode=mode,
            trigger_source=trigger_source,
            trigger_rule_id=trigger_rule_id,
            preferred_cycles=resolved_cycles,
            budget_cap=budget_cap,
            expected_name=(expected_name or "").strip(),
            payment_policy=payment_policy,
            custom_options=custom_options or {},
            channels=resolved_channels,
        )

    async def _execute_order(
        self,
        *,
        order_id: int,
        pid: int,
        mode: CheckoutMode,
        trigger_source: TriggerSource,
        trigger_rule_id: int | None,
        preferred_cycles: list[str],
        budget_cap: Decimal | None,
        expected_name: str,
        payment_policy: PaymentPolicy,
        custom_options: dict[str, str],
        channels: list[str],
    ) -> OrderModel:
        # Load runtime checkout preferences before acquiring exclusive browser slot
        async with self.db.session() as session:
            settings_repo = SystemSettingsRepository(session, self.secret_manager)
            auto_clear_cart = await settings_repo.get_bool(
                "AUTO_CLEAR_CART",
                self.settings.AUTO_CLEAR_CART,
            )
            default_gateway = (
                await settings_repo.get_value(
                    "DEFAULT_PAYMENT_GATEWAY",
                    self.settings.DEFAULT_PAYMENT_GATEWAY,
                )
            ).strip() or "auto"

            order_repo = OrderRepository(session)
            await order_repo.update_order_status(order_id, "verifying")
            if trigger_source == "pid_rule":
                rule = await PidWatchRuleRepository(session).get_by_pid(pid)
                if rule is not None and mode == "auto_buy":
                    rule.status = "verifying"
                    rule.updated_at = int(time.time())
            verifying_snapshot = (await order_repo.get_by_id(order_id)).to_dict()  # type: ignore[union-attr]

        if self.event_bus is not None:
            await self.event_bus.publish("order.updated", verifying_snapshot)

        base_url = self.dmit_base_url
        submitting_checkpoint_saved = False

        async def _driver_task(ctx: Any) -> dict[str, Any]:
            nonlocal submitting_checkpoint_saved

            # Step 1: Auto clear residual shopping cart
            if auto_clear_cart:
                empty_snap = await _ctx_goto(
                    ctx, f"{base_url}/cart.php?a=empty&language=english"
                )
                empty_cls = classify_pid_page(pid, empty_snap)
                if empty_cls.state == "gated":
                    return {
                        "outcome": "gated",
                        "snapshot": empty_snap,
                        "reason": empty_cls.gate_reason,
                    }

                view_snap = await _ctx_goto(
                    ctx, f"{base_url}/cart.php?a=view&language=english"
                )
                cart = parse_cart_view(view_snap.html)
                if not cart.is_empty and cart.has_empty_cart_button:
                    await _ctx_click_nav(ctx, "#btnEmptyCart")
                    if callable(getattr(ctx, "evaluate", None)):
                        has_empty_modal = await ctx.evaluate(
                            "Boolean(document.querySelector('#modalEmptyCart button[type=\"submit\"]'))"
                        )
                        if has_empty_modal:
                            await _ctx_click_nav(
                                ctx, '#modalEmptyCart button[type="submit"]'
                            )
                    view_snap = await _ctx_goto(
                        ctx, f"{base_url}/cart.php?a=view&language=english"
                    )
                    cart = parse_cart_view(view_snap.html)

                if not cart.is_empty and cart.remove_urls:
                    for rem_href in cart.remove_urls:
                        rem_full = urljoin(f"{base_url}/", rem_href)
                        await _ctx_goto(ctx, rem_full)
                    view_snap = await _ctx_goto(
                        ctx, f"{base_url}/cart.php?a=view&language=english"
                    )
                    cart = parse_cart_view(view_snap.html)

                if not cart.is_empty:
                    return {
                        "outcome": "needs_review",
                        "reason": "无法自动清空购物车内的历史残留商品，为防误合并结算已中止",
                    }

            # Step 2: Load configuration page & verify title + select cycle <= budget_cap
            cfg_url = f"{base_url}/cart.php?a=add&pid={pid}&language=english"
            cfg_snap = await _ctx_goto(ctx, cfg_url)
            probed = classify_pid_page(pid, cfg_snap)
            if probed.state == "gated":
                return {
                    "outcome": "gated",
                    "snapshot": cfg_snap,
                    "reason": probed.gate_reason,
                }
            if probed.state in {"out_of_stock", "not_found"}:
                return {
                    "outcome": "sold_out",
                    "reason": f"结账复检发现商品已无现货 ({probed.state})",
                }

            official_name = extract_product_title(cfg_snap.html) or probed.name or ""
            if not official_name:
                return {
                    "outcome": "needs_review",
                    "reason": "商品配置页未识别到官方商品标题 (#frmConfigureProduct)",
                }
            if expected_name and (
                expected_name.lower() not in official_name.lower()
                and official_name.lower() not in expected_name.lower()
            ):
                return {
                    "outcome": "failed",
                    "product_name": official_name,
                    "reason": f"官方商品标题校验不匹配：期望 {expected_name!r}，实际 {official_name!r}",
                }

            selected_cycle = _pick_affordable_cycle(
                probed.cycles,
                preferred_cycles,
                budget_cap,
            )
            if probed.cycles and selected_cycle is None:
                return {
                    "outcome": "failed",
                    "product_name": official_name,
                    "reason": f"配置页全部可选账期价格均超出预算硬上限 ${budget_cap} USD",
                }
            chosen_cycle = selected_cycle or (
                preferred_cycles[0] if preferred_cycles else "annually"
            )

            # Wait for DMIT async SSH keystore picker & auto-fill hostname/rootpw if needed
            await _prepare_dmit_config_form(ctx, custom_options)

            # Set billingcycle via DMIT .billing-cycle-box + <select> or radio
            if callable(getattr(ctx, "evaluate", None)):
                await ctx.evaluate(
                    f"""(() => {{
                        const box = document.querySelector({json.dumps(f'.billing-cycle-box[value="{chosen_cycle}"]')});
                        if (box) {{
                            box.click();
                            return true;
                        }}
                        return false;
                    }})()"""
                )
            set_sel = await _ctx_set_value(
                ctx, 'select[name="billingcycle"]', chosen_cycle
            )
            if not set_sel:
                await _ctx_set_checked(
                    ctx,
                    f'input[name="billingcycle"][value="{chosen_cycle}"]',
                    True,
                )

            # Fill custom configoption / customfield inputs (supporting radio, checkbox, select, text, textarea)
            for field_name, field_val in custom_options.items():
                await _apply_custom_option(ctx, field_name, str(field_val))

            clicked_cfg = await _ctx_click_nav(
                ctx, "#btnCompleteProductConfig", timeout_s=15.0
            )
            if not clicked_cfg:
                return {
                    "outcome": "needs_review",
                    "product_name": official_name,
                    "reason": "商品配置页缺少提交按钮 #btnCompleteProductConfig",
                }

            if callable(getattr(ctx, "evaluate", None)) and callable(
                getattr(ctx, "get_snapshot", None)
            ):
                post_cfg_snap = await _ctx_get_snapshot(ctx)
                post_cfg_url = (post_cfg_snap.final_url or "").lower()
                if "a=confproduct" in post_cfg_url or "a=add" in post_cfg_url:
                    cfg_err = extract_visible_validation_error(post_cfg_snap.html)
                    if cfg_err:
                        return {
                            "outcome": "failed",
                            "product_name": official_name,
                            "billing_cycle": chosen_cycle,
                            "reason": f"商品配置页校验未通过：{cfg_err}",
                        }
                elif "a=confdomains" in post_cfg_url:
                    await _ctx_click_nav(
                        ctx,
                        '#frmProductDomainSelections button[type="submit"], #btnDomainContinue',
                        timeout_s=15.0,
                    )

            # Step 3: Verify /cart.php?a=view unique item, qty==1, USD, and recurring/due <= budget
            cart_snap = await _ctx_goto(
                ctx, f"{base_url}/cart.php?a=view&language=english"
            )
            cart_view = parse_cart_view(cart_snap.html)
            if not cart_view.is_usd:
                return {
                    "outcome": "failed",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "reason": f"购物车结算币种非 USD ({cart_view.currency_code})，已触发安全熔断",
                }
            if (
                cart_view.is_empty
                or len(cart_view.items) != 1
                or cart_view.total_quantity != 1
            ):
                return {
                    "outcome": "needs_review",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "reason": (
                        f"购物车商品校验异常：期望唯一 1 件商品，实际共 {len(cart_view.items)} 项 / 总数量 {cart_view.total_quantity}"
                    ),
                }

            cart_due = cart_view.total_due_today_usd
            if cart_due is None or cart_due <= Decimal("0.00"):
                return {
                    "outcome": "needs_review",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "reason": f"购物车应付金额异常 ({cart_view.total_due_raw!r})",
                }
            if budget_cap is not None and cart_due > budget_cap:
                return {
                    "outcome": "failed",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "total_due_usd": str(cart_due),
                    "reason": f"购物车今日应付 ${cart_due} USD 超出预算硬上限 ${budget_cap} USD",
                }

            rec_due = cart_view.recurring_by_cycle.get(chosen_cycle) or cart_view.recurring_usd
            if budget_cap is not None and rec_due is not None and rec_due > budget_cap:
                return {
                    "outcome": "failed",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "total_due_usd": str(cart_due),
                    "reason": f"购物车续费金额 ${rec_due} USD 超出预算硬上限 ${budget_cap} USD",
                }

            # Step 4: Load /cart.php?a=checkout & validate login, USD, totalCartPrice, gateway, credit policy
            chk_snap = await _ctx_goto(
                ctx, f"{base_url}/cart.php?a=checkout&language=english"
            )
            chk_gate = classify_pid_page(pid, chk_snap)
            if chk_gate.state == "gated":
                return {
                    "outcome": "gated",
                    "snapshot": chk_snap,
                    "product_name": official_name,
                    "reason": chk_gate.gate_reason,
                }

            await _wait_for_page_scripts_ready(ctx)

            chk = parse_checkout_page(chk_snap.html)
            if not chk.is_logged_in:
                return {
                    "outcome": "login_expired",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "reason": "结账页未检测到客户登录态 (logout.php)，需人工重新登录",
                }
            if not chk.has_checkout_form:
                return {
                    "outcome": "needs_review",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "reason": "结账页未找到 #frmCheckout 表单",
                }
            if not chk.is_usd:
                return {
                    "outcome": "failed",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "reason": f"结账页币种非 USD ({chk.currency_code})，已阻断提交",
                }

            final_due = chk.total_due_usd if chk.total_due_usd is not None else cart_due
            if budget_cap is not None and final_due > budget_cap:
                return {
                    "outcome": "failed",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "total_due_usd": str(final_due),
                    "reason": f"结账页总价 ${final_due} USD 超出预算硬上限 ${budget_cap} USD",
                }

            # Resolve non-credit-card gateway (supports token matching such as 'alipay' -> 'antom_alipay_cn')
            chosen_gateway: str | None
            if default_gateway.lower() == "auto":
                chosen_gateway = chk.recommended_gateway
            else:
                chosen_gateway = match_gateway_preference(
                    chk.non_cc_gateways, default_gateway
                )

            # Apply payment_policy (credit_or_manual | manual_invoice | credit_only)
            payment_used: str
            if payment_policy == "credit_only":
                if not chk.has_full_credit:
                    return {
                        "outcome": "failed",
                        "product_name": official_name,
                        "billing_cycle": chosen_cycle,
                        "total_due_usd": str(final_due),
                        "reason": "credit_only 策略要求账户余额全额覆盖，当前余额不足以全额支付",
                    }
                payment_used = "credit"
                if chk.has_use_credit_option:
                    await _ctx_set_use_credit(ctx, True)
                if chk.has_skip_credit_option:
                    await _ctx_set_checked(ctx, "#skipCreditOnCheckout", False)
                if chosen_gateway:
                    await _ctx_set_checked(
                        ctx,
                        f'input[name="paymentmethod"][value="{chosen_gateway}"]',
                        True,
                    )
            elif payment_policy == "manual_invoice":
                if not chosen_gateway:
                    return {
                        "outcome": "failed",
                        "product_name": official_name,
                        "billing_cycle": chosen_cycle,
                        "total_due_usd": str(final_due),
                        "reason": "结账页无可用非信用卡支付网关（所有网关均要求输入信用卡），已阻断提交",
                    }
                payment_used = "manual_invoice"
                if chk.has_skip_credit_option:
                    await _ctx_set_checked(ctx, "#skipCreditOnCheckout", True)
                if chk.has_use_credit_option:
                    await _ctx_set_use_credit(ctx, False)
                await _ctx_set_checked(
                    ctx,
                    f'input[name="paymentmethod"][value="{chosen_gateway}"]',
                    True,
                )
            else:
                # credit_or_manual (AC-09.2)
                if chk.has_full_credit:
                    payment_used = "credit"
                    if chk.has_use_credit_option:
                        await _ctx_set_use_credit(ctx, True)
                    if chk.has_skip_credit_option:
                        await _ctx_set_checked(ctx, "#skipCreditOnCheckout", False)
                    if chosen_gateway:
                        await _ctx_set_checked(
                            ctx,
                            f'input[name="paymentmethod"][value="{chosen_gateway}"]',
                            True,
                        )
                else:
                    if not chosen_gateway:
                        return {
                            "outcome": "failed",
                            "product_name": official_name,
                            "billing_cycle": chosen_cycle,
                            "total_due_usd": str(final_due),
                            "reason": "账户余额不足全额抵扣且无可用非信用卡网关，已阻断提交",
                        }
                    payment_used = "manual_invoice"
                    if chk.has_skip_credit_option:
                        await _ctx_set_checked(ctx, "#skipCreditOnCheckout", True)
                    if chk.has_use_credit_option:
                        await _ctx_set_use_credit(ctx, False)
                    await _ctx_set_checked(
                        ctx,
                        f'input[name="paymentmethod"][value="{chosen_gateway}"]',
                        True,
                    )

            if chk.has_accept_tos:
                await _ctx_set_checked(ctx, "#accepttos", True)

            # Step 5: dry_run stops BEFORE clicking #btnCompleteOrder (0 submissions! AC-09.1)
            if mode == "dry_run":
                if auto_clear_cart:
                    await _ctx_goto(
                        ctx, f"{base_url}/cart.php?a=empty&language=english"
                    )
                return {
                    "outcome": "dry_run_completed",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "total_due_usd": str(final_due),
                    "gateway_code": chosen_gateway or "",
                    "available_gateways": chk.non_cc_gateways,
                }

            # Step 6: Live auto_buy — persist `submitting` checkpoint BEFORE clicking submit! (AC-10.2)
            if not chk.has_submit_button:
                return {
                    "outcome": "needs_review",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "total_due_usd": str(final_due),
                    "reason": "结账页未找到最终提交按钮 #btnCompleteOrder",
                }

            await self._persist_submitting_checkpoint(
                order_id=order_id,
                pid=pid,
                trigger_source=trigger_source,
                product_name=official_name,
                billing_cycle=chosen_cycle,
                total_due_usd=str(final_due),
                payment_used=payment_used,
                gateway_code=chosen_gateway or "",
                available_gateways=chk.non_cc_gateways,
            )
            submitting_checkpoint_saved = True

            try:
                submitted = await _ctx_click_nav(ctx, "#btnCompleteOrder", timeout_s=25.0)
                if not submitted:
                    return {
                        "outcome": "needs_review",
                        "product_name": official_name,
                        "billing_cycle": chosen_cycle,
                        "total_due_usd": str(final_due),
                        "payment_used": payment_used,
                        "gateway_code": chosen_gateway or "",
                        "reason": "点击 #btnCompleteOrder 返回失败，状态未知请人工核对账单",
                    }
                confirm_snap = await _ctx_get_snapshot(ctx)
            except Exception as exc:
                return {
                    "outcome": "needs_review",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "total_due_usd": str(final_due),
                    "payment_used": payment_used,
                    "gateway_code": chosen_gateway or "",
                    "reason": f"点击提交后等待响应超时或网络中断 ({exc})，严禁自动重提，请核查 DMIT 账单",
                }

            conf = parse_order_confirmation(confirm_snap.html, confirm_snap.final_url)
            dmit_order_id = conf.dmit_order_id or ""
            dmit_invoice_id = conf.dmit_invoice_id or ""
            raw_invoice_url = conf.invoice_url or ""

            if not dmit_invoice_id:
                seen_inv = str(getattr(ctx, "last_seen_invoice_url", "") or "")
                if seen_inv:
                    seen_conf = parse_order_confirmation("", seen_inv)
                    if seen_conf.dmit_invoice_id:
                        dmit_invoice_id = seen_conf.dmit_invoice_id
                        raw_invoice_url = seen_conf.invoice_url or ""

            if not (dmit_order_id or dmit_invoice_id):
                confirm_url_low = (confirm_snap.final_url or "").lower()
                if "a=checkout" in confirm_url_low:
                    chk_err = extract_visible_validation_error(confirm_snap.html)
                    if chk_err:
                        return {
                            "outcome": "needs_review",
                            "product_name": official_name,
                            "billing_cycle": chosen_cycle,
                            "total_due_usd": str(final_due),
                            "payment_used": payment_used,
                            "gateway_code": chosen_gateway or "",
                            "reason": f"提交结账表单后结账页返回提示：{chk_err}（请人工核对账单）",
                        }
                else:
                    # Browser redirected away from a=checkout (e.g. external Alipay/Stripe gateway or a=complete):
                    # recover the newly created unpaid invoice ID directly from /clientarea.php?action=invoices.
                    try:
                        inv_snap = await _ctx_goto(
                            ctx,
                            f"{base_url}/clientarea.php?action=invoices&language=english",
                        )
                        latest_unpaid = extract_latest_unpaid_invoice_id(inv_snap.html)
                        if latest_unpaid:
                            dmit_invoice_id = latest_unpaid
                            raw_invoice_url = f"{base_url}/viewinvoice.php?id={latest_unpaid}"
                    except Exception:
                        pass

            resolved_invoice_url = ""
            if dmit_invoice_id:
                resolved_invoice_url = f"{base_url}/viewinvoice.php?id={dmit_invoice_id}"
            elif raw_invoice_url:
                resolved_invoice_url = (
                    urljoin(f"{base_url}/", raw_invoice_url)
                    if not raw_invoice_url.startswith(("http://", "https://"))
                    else raw_invoice_url
                )

            has_confirmation = bool(
                dmit_order_id or dmit_invoice_id or resolved_invoice_url
            )
            if not has_confirmation and payment_used != "credit":
                return {
                    "outcome": "needs_review",
                    "product_name": official_name,
                    "billing_cycle": chosen_cycle,
                    "total_due_usd": str(final_due),
                    "payment_used": payment_used,
                    "gateway_code": chosen_gateway or "",
                    "reason": "已提交结账表单但响应页未提取到订单号或 viewinvoice.php 链接，请人工核对",
                }

            return {
                "outcome": "completed",
                "product_name": official_name,
                "billing_cycle": chosen_cycle,
                "total_due_usd": str(final_due),
                "payment_used": payment_used,
                "gateway_code": chosen_gateway or "",
                "dmit_order_id": dmit_order_id,
                "dmit_invoice_id": dmit_invoice_id,
                "invoice_url": resolved_invoice_url,
                "is_paid": bool(conf.is_paid or payment_used == "credit"),
                "available_gateways": chk.non_cc_gateways,
            }

        try:
            result = await self.browser.run_exclusive_checkout(_driver_task)
        except Exception as exc:
            if submitting_checkpoint_saved:
                result = {
                    "outcome": "needs_review",
                    "reason": f"提交阶段浏览器异常中断 ({exc})，严禁自动重提，请人工核对账单",
                }
            else:
                result = {
                    "outcome": "failed",
                    "reason": f"提交前结账校验异常 ({exc})",
                }

        return await self._finalize_checkout_result(
            order_id=order_id,
            pid=pid,
            mode=mode,
            trigger_source=trigger_source,
            trigger_rule_id=trigger_rule_id,
            channels=channels,
            result=result,
        )

    async def _persist_submitting_checkpoint(
        self,
        *,
        order_id: int,
        pid: int,
        trigger_source: TriggerSource,
        product_name: str,
        billing_cycle: str,
        total_due_usd: str,
        payment_used: str,
        gateway_code: str,
        available_gateways: list[str],
    ) -> None:
        async with self.db.session() as session:
            order_repo = OrderRepository(session)
            updated = await order_repo.update_order_status(
                order_id,
                "submitting",
                product_name=product_name,
                billing_cycle=billing_cycle,
                total_due_usd=total_due_usd,
                payment_used=payment_used,
                gateway_code=gateway_code,
            )
            if trigger_source == "pid_rule":
                rule = await PidWatchRuleRepository(session).get_by_pid(pid)
                if rule is not None:
                    rule.status = "submitting"
                    rule.updated_at = int(time.time())
            if available_gateways:
                await BrowserSessionRepository(session).update_state(
                    available_gateways=available_gateways
                )
            snap_dict = updated.to_dict() if updated is not None else None

        if self.event_bus is not None and snap_dict is not None:
            await self.event_bus.publish("order.updated", snap_dict)

    async def _finalize_checkout_result(
        self,
        *,
        order_id: int,
        pid: int,
        mode: CheckoutMode,
        trigger_source: TriggerSource,
        trigger_rule_id: int | None,
        channels: list[str],
        result: dict[str, Any],
    ) -> OrderModel:
        outcome = str(result.get("outcome") or "failed")
        reason = str(result.get("reason") or "")
        buy_url = f"{self.dmit_base_url}/cart.php?a=add&pid={pid}&language=english"

        if outcome == "gated" and self.on_gate_detected is not None:
            snap = result.get("snapshot")
            if isinstance(snap, RawPageSnapshot):
                await self.on_gate_detected(snap, reason)

        event_dict: dict[str, Any] | None = None
        browser_health_changed: dict[str, Any] | None = None

        async with self.db.session() as session:
            order_repo = OrderRepository(session)
            pid_rule_repo = PidWatchRuleRepository(session)
            val_rule_repo = ValueSnipeRuleRepository(session)
            event_repo = EventRepository(session)
            b_repo = BrowserSessionRepository(session)

            pid_rule = await pid_rule_repo.get_by_pid(pid)

            if outcome == "dry_run_completed":
                order = await order_repo.update_order_status(
                    order_id,
                    "completed",
                    product_name=result.get("product_name", ""),
                    billing_cycle=result.get("billing_cycle", ""),
                    total_due_usd=result.get("total_due_usd", "0.00"),
                    payment_used="none",
                    gateway_code=result.get("gateway_code", ""),
                    is_paid=False,
                    error_detail="",
                )
                if pid_rule is not None and pid_rule.status in {"queued", "verifying"}:
                    pid_rule.status = "armed"
                    pid_rule.updated_at = int(time.time())
                if result.get("available_gateways"):
                    await b_repo.update_state(
                        available_gateways=result["available_gateways"]
                    )
                evt = await event_repo.create_event(
                    kind="snipe_order",
                    severity="info",
                    pid=pid,
                    order_id=order_id,
                    title=f"[演练通过] {result.get('product_name')} (PID #{pid})",
                    message=(
                        f"结账演练核价通过：账期 {result.get('billing_cycle')}，"
                        f"金额 ${result.get('total_due_usd')} USD，优选网关 {result.get('gateway_code') or 'credit'}（零实际提交）。"
                    ),
                    action_url=buy_url,
                    channels=channels,
                )
                event_dict = evt.to_dict()

            elif outcome == "completed":
                invoice_url = str(result.get("invoice_url") or "")
                is_paid = bool(result.get("is_paid"))
                payment_used = str(result.get("payment_used") or "manual_invoice")
                order = await order_repo.update_order_status(
                    order_id,
                    "completed",
                    product_name=result.get("product_name", ""),
                    billing_cycle=result.get("billing_cycle", ""),
                    total_due_usd=result.get("total_due_usd", "0.00"),
                    payment_used=payment_used,
                    gateway_code=result.get("gateway_code", ""),
                    dmit_order_id=result.get("dmit_order_id", ""),
                    dmit_invoice_id=result.get("dmit_invoice_id", ""),
                    invoice_url=invoice_url,
                    is_paid=is_paid,
                    error_detail="",
                )
                if pid_rule is not None:
                    pid_rule.status = "completed"
                    pid_rule.updated_at = int(time.time())
                if trigger_source == "value_rule" and trigger_rule_id is not None:
                    await val_rule_repo.increment_matched_orders(trigger_rule_id)

                pay_desc = (
                    "已通过账户余额全额秒付"
                    if is_paid
                    else f"已成功锁单待付（网关: {result.get('gateway_code')}），请尽快前往账单页完成支付"
                )
                evt = await event_repo.create_event(
                    kind="snipe_order",
                    severity="success" if is_paid else "critical",
                    pid=pid,
                    order_id=order_id,
                    title=(
                        f"{'抢购成交已付清' if is_paid else '抢购锁单成功 · 待立即付款'} · "
                        f"{result.get('product_name')} (PID #{pid})"
                    ),
                    message=(
                        f"{pay_desc}。订单号: {result.get('dmit_order_id') or '-'} · "
                        f"账单号: {result.get('dmit_invoice_id') or '-'} · "
                        f"金额: ${result.get('total_due_usd')} USD ({result.get('billing_cycle')})"
                    ),
                    action_url=invoice_url or buy_url,
                    channels=channels,
                )
                event_dict = evt.to_dict()

            elif outcome in {"needs_review", "login_expired"}:
                if outcome == "login_expired":
                    b_state = await b_repo.update_state(
                        health_status="login_expired",
                        last_error_message=reason,
                    )
                    browser_health_changed = b_state.to_dict()

                order = await order_repo.update_order_status(
                    order_id,
                    "needs_review",
                    product_name=result.get("product_name", ""),
                    billing_cycle=result.get("billing_cycle", ""),
                    total_due_usd=result.get("total_due_usd", "0.00"),
                    payment_used=result.get("payment_used", "none"),
                    gateway_code=result.get("gateway_code", ""),
                    error_detail=reason,
                )
                if pid_rule is not None:
                    pid_rule.status = "needs_review"
                    pid_rule.updated_at = int(time.time())

                evt = await event_repo.create_event(
                    kind="gate_alert" if outcome == "login_expired" else "snipe_order",
                    severity="critical",
                    pid=pid,
                    order_id=order_id,
                    title=f"抢购单需人工复核 · PID #{pid}",
                    message=reason,
                    action_url=f"{self.dmit_base_url}/clientarea.php?action=invoices",
                    channels=channels,
                )
                event_dict = evt.to_dict()

            else:
                # sold_out / gated / pre-submit validation failure -> safe to mark failed (0 submissions happened)
                if outcome == "gated" and self.on_gate_detected is None:
                    snap = result.get("snapshot")
                    ray_id = snap.cf_ray if isinstance(snap, RawPageSnapshot) else ""
                    b_state = await b_repo.update_state(
                        health_status="challenge_gated",
                        last_gate_ray_id=ray_id,
                        last_error_message=reason,
                    )
                    browser_health_changed = b_state.to_dict()

                order = await order_repo.update_order_status(
                    order_id,
                    "failed",
                    product_name=result.get("product_name", ""),
                    billing_cycle=result.get("billing_cycle", ""),
                    total_due_usd=result.get("total_due_usd", "0.00"),
                    error_detail=reason,
                )
                if pid_rule is not None and pid_rule.status in {"queued", "verifying"}:
                    pid_rule.status = "armed"
                    pid_rule.updated_at = int(time.time())

                if outcome != "sold_out":
                    evt = await event_repo.create_event(
                        kind="gate_alert" if outcome == "gated" else "snipe_order",
                        severity="warning",
                        pid=pid,
                        order_id=order_id,
                        title=f"结账前安全校验阻断 · PID #{pid}",
                        message=reason,
                        action_url=buy_url,
                        channels=channels,
                    )
                    event_dict = evt.to_dict()

            assert order is not None
            final_order_dict = order.to_dict()

        if self.event_bus is not None:
            if browser_health_changed is not None:
                await self.event_bus.publish("browser.health_changed", browser_health_changed)
            await self.event_bus.publish("order.updated", final_order_dict)
            if event_dict is not None:
                await self.event_bus.publish("event.created", event_dict)

        return order


def _pick_affordable_cycle(
    cycles: dict[str, Any],
    preferred_cycles: list[str],
    budget_cap: Decimal | None,
) -> str | None:
    if not cycles:
        return None
    search_order = list(preferred_cycles) if preferred_cycles else list(_DEFAULT_CYCLE_ORDER)
    for c_name in search_order:
        quote = cycles.get(c_name)
        if quote is None:
            continue
        q_usd = _parse_decimal(
            quote.order_usd if hasattr(quote, "order_usd") else quote.get("order_usd")
        )
        if q_usd is None:
            continue
        if budget_cap is None or q_usd <= budget_cap:
            return c_name
    return None


async def _ctx_goto(ctx: Any, url: str) -> RawPageSnapshot:
    return await ctx.goto(url)


async def _ctx_get_snapshot(ctx: Any) -> RawPageSnapshot:
    return await ctx.get_snapshot()


async def _ctx_set_value(ctx: Any, selector: str, value: str) -> bool:
    return bool(await ctx.set_value(selector, value))


async def _ctx_set_checked(ctx: Any, selector: str, checked: bool) -> bool:
    return bool(await ctx.set_checked(selector, checked))


async def _ctx_set_use_credit(ctx: Any, checked: bool) -> bool:
    """Toggle WHMCS full-credit (#useFullCreditOnCheckout) and/or partial-credit (#useCreditOnCheckout) inputs."""
    r_full = await _ctx_set_checked(ctx, "#useFullCreditOnCheckout", checked)
    r_part = await _ctx_set_checked(ctx, "#useCreditOnCheckout", checked)
    return bool(r_full or r_part)


async def _wait_for_page_scripts_ready(ctx: Any, *, timeout_s: float = 4.5) -> None:
    """Wait for Cloudflare Rocket Loader (`__cfRLUnblockHandlers`) and WHMCS jQuery scripts to finish executing."""
    eval_fn = getattr(ctx, "evaluate", None)
    if not callable(eval_fn):
        return
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        ready = await eval_fn(
            """(() => {
                const html = document.documentElement ? document.documentElement.outerHTML : '';
                const usesRocketLoader = Boolean(
                    document.querySelector('script[src*="rocket-loader"]')
                    || html.includes('__cfRLUnblockHandlers')
                );
                if (usesRocketLoader && !window.__cfRLUnblockHandlers) {
                    return false;
                }
                const usesWhmcsJq = Boolean(document.querySelector('script[src*="scripts.min.js"]'));
                if (usesWhmcsJq && !window.jQuery) {
                    return false;
                }
                return true;
            })()"""
        )
        if ready:
            return
        await asyncio.sleep(0.15)


async def _prepare_dmit_config_form(
    ctx: Any,
    custom_options: dict[str, str],
) -> None:
    """Wait for Rocket Loader, WHMCS form submit handler, and DMIT async SSH keystore auto-pick."""
    eval_fn = getattr(ctx, "evaluate", None)
    if not callable(eval_fn):
        return

    await _wait_for_page_scripts_ready(ctx, timeout_s=5.0)

    fallback_host = f"DMIT-{secrets.token_hex(5)}"
    fallback_pw = f"Dm!t{secrets.token_urlsafe(12)}9#"
    custom_keys_json = json.dumps(list(custom_options.keys()))

    # 1. Wait up to 5.0s for WHMCS jQuery submit handler on #frmConfigureProduct + #dmitSshKeySection keystore AJAX
    deadline = asyncio.get_running_loop().time() + 5.0
    while asyncio.get_running_loop().time() < deadline:
        ready = await eval_fn(
            f"""(() => {{
                const form = document.getElementById('frmConfigureProduct');
                if (
                    form
                    && !form.getAttribute('action')
                    && document.querySelector('script[src*="scripts.min.js"]')
                    && window.jQuery
                    && typeof window.jQuery._data === 'function'
                ) {{
                    const evts = window.jQuery._data(form, 'events');
                    if (!evts || !evts.submit) return false;
                }}
                const sec = document.getElementById('dmitSshKeySection');
                if (!sec) return true;
                const customKeys = new Set({custom_keys_json});
                const keyField = document.getElementById('dmitSshKey');
                if (keyField && keyField.name && customKeys.has(keyField.name)) return true;
                const optBadge = document.getElementById('dmitSshKeyOptional');
                if (optBadge && !optBadge.classList.contains('hidden')) return true;
                const hasSshCartScript = Boolean(document.querySelector('script[src*="ssh_keys"][src*="cart.js"]'));
                if (hasSshCartScript && !window.DmitSshKeysPicker) return false;
                if (sec.querySelector('.ssh_keys_loading')) return false;
                if (keyField && (keyField.value || '').trim().length > 0) return true;
                const msgBox = document.getElementById('dmitSshKeyKeystoreMsg');
                if (msgBox && !msgBox.classList.contains('hidden')) return true;
                return !window.DmitSshKeysPicker && !hasSshCartScript;
            }})()"""
        )
        if ready:
            break
        await asyncio.sleep(0.15)

    # 2. Ensure #inputHostname and #inputRootpw are populated if main.js has not filled them yet
    await eval_fn(
        f"""(() => {{
            const customKeys = new Set({custom_keys_json});
            const hostInp = document.querySelector('#frmConfigureProduct #inputHostname, #frmConfigureProduct input[name="hostname"]');
            if (hostInp && !customKeys.has('hostname') && !(hostInp.value || '').trim()) {{
                hostInp.value = {json.dumps(fallback_host)};
                hostInp.dispatchEvent(new Event('input', {{ bubbles: true }}));
                hostInp.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }}
            const pwInp = document.querySelector('#frmConfigureProduct #inputRootpw, #frmConfigureProduct input[name="rootpw"]');
            if (pwInp && !customKeys.has('rootpw') && !(pwInp.value || '').trim()) {{
                pwInp.value = {json.dumps(fallback_pw)};
                pwInp.dispatchEvent(new Event('input', {{ bubbles: true }}));
                pwInp.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }}
            return true;
        }})()"""
    )


async def _apply_custom_option(ctx: Any, field_name: str, field_val: str) -> bool:
    """Apply a configurable option or custom field regardless of select / radio / checkbox / text input type."""
    eval_fn = getattr(ctx, "evaluate", None)
    if callable(eval_fn):
        kind = await eval_fn(
            f"""(() => {{
                const el = document.querySelector({json.dumps(f'[name="{field_name}"]')});
                if (!el) return 'missing';
                if (el.tagName === 'INPUT') return (el.type || 'text').toLowerCase();
                return el.tagName.toLowerCase();
            }})()"""
        )
        if kind == "radio":
            await eval_fn(
                f"""(() => {{
                    const osOpt = document.querySelector({json.dumps(f'.os-option[data-name="{field_name}"][data-value="{field_val}"]')});
                    if (osOpt) {{ osOpt.click(); return true; }}
                    const boxOpt = document.querySelector({json.dumps(f'.custom-radio-box[name="{field_name}"][value="{field_val}"]')});
                    if (boxOpt) {{ boxOpt.click(); return true; }}
                    return false;
                }})()"""
            )
            return await _ctx_set_checked(
                ctx,
                f'input[name="{field_name}"][value="{field_val}"]',
                True,
            )
        if kind == "checkbox":
            want = field_val.strip().lower() not in {"", "0", "false", "no", "off"}
            return await _ctx_set_checked(ctx, f'input[name="{field_name}"]', want)

    return await _ctx_set_value(ctx, f'[name="{field_name}"]', field_val)


async def _ctx_click_nav(ctx: Any, selector: str, *, timeout_s: float = 15.0) -> bool:
    click_nav = getattr(ctx, "click_and_wait_navigation", None)
    if callable(click_nav):
        return bool(await click_nav(selector, timeout_s=timeout_s))
    return bool(await ctx.click(selector))
