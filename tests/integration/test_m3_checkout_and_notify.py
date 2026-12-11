"""M3 Integration tests: WHMCS CheckoutOrchestrator, safety guards, NotificationHub, TelegramBotController, and M3 REST APIs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
from pathlib import Path
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
import httpx
import pytest

from backend.api.deps import install_error_handlers
from backend.api.orders import router as orders_router
from backend.api.settings import router as settings_router
from backend.api.triggers import router as triggers_router
from backend.config import Settings
from backend.core.events import AsyncEventBus
from backend.core.security import SESSION_COOKIE_NAME, SecretManager
from backend.core.types import RawPageSnapshot
from backend.infra.db import (
    DatabaseManager,
    EventRepository,
    NotificationDeliveryRepository,
    OrderRepository,
    PidWatchRuleRepository,
    SystemSettingsRepository,
    ValueSnipeRuleRepository,
    run_startup_migrations,
    seed_database,
)
from backend.infra.notify import NotificationHub
from backend.services.checkout import CheckoutOrchestrator
from backend.services.telegram_bot import TelegramBotController


@dataclass
class FakeWhmcsState:
    """In-memory programmable fake WHMCS simulator driving CheckoutOrchestrator deterministically."""

    base_url: str = "http://127.0.0.1:18080"
    stock_by_pid: dict[int, str] = field(default_factory=lambda: {186: "in_stock", 256: "in_stock"})
    price_by_pid: dict[int, str] = field(default_factory=lambda: {186: "49.90", 256: "49.90"})
    name_by_pid: dict[int, str] = field(
        default_factory=lambda: {
            186: "LAX.AN4.Pro.MALIBU",
            256: "LAX.AN4.Pro.FLASH256",
        }
    )
    currency_prefix: str = "$"
    currency_suffix: str = "USD"
    logged_in: bool = True
    full_credit: bool = False
    partial_credit: bool = True
    cc_only_gateways: bool = False
    fail_on_submit_click: bool = False

    cart_items: list[tuple[int, str, str, str]] = field(
        default_factory=lambda: [(999, "Residual.Old.Item", "annually", "99.00")]
    )
    selected_cycle: str = "annually"
    selected_gateway: str = ""
    skip_credit_checked: bool = False
    use_credit_checked: bool = False
    accept_tos_checked: bool = False
    submit_clicks: int = 0
    current_url: str = ""
    current_html: str = ""


class FakeWhmcsBrowser:
    """Offline BrowserDriverAdapter simulating WHMCS multi-step DOM without external network."""

    def __init__(self, state: FakeWhmcsState) -> None:
        self.state = state
        self.dmit_base_url = state.base_url
        self.is_running = True

    async def start(self) -> None:
        self.is_running = True

    async def stop(self) -> None:
        self.is_running = False

    async def fetch_page(
        self,
        url: str,
        *,
        priority: int = 10,
        timeout_s: float = 20.0,
    ) -> RawPageSnapshot:
        html, final_url, status = self._render_url(url)
        self.state.current_url = final_url
        self.state.current_html = html
        return RawPageSnapshot(
            requested_url=url,
            final_url=final_url,
            http_status=status,
            title="Fake WHMCS",
            html=html,
            elapsed_ms=12,
        )

    async def run_exclusive_checkout(
        self,
        task_fn: Callable[[Any], Any],
    ) -> dict[str, Any]:
        ctx = _FakeCheckoutCtx(self)
        return await task_fn(ctx)

    async def inspect_account(self) -> dict[str, Any]:
        return {
            "health_status": "healthy" if self.state.logged_in else "login_expired",
            "logged_in": self.state.logged_in,
            "masked_email": "ad***@example.com",
            "credit_balance_usd": "100.00" if self.state.full_credit else "12.00",
            "cart_item_count": len(self.state.cart_items),
        }

    async def open_visible_takeover(self, target_url: str = "") -> str:
        return "local_window"

    def _render_url(self, url: str) -> tuple[str, str, int]:
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        action = (qs.get("a") or [""])[0]

        if action == "empty":
            self.state.cart_items.clear()
            return (
                '<html><body><div class="view-cart-empty">Your Shopping Cart is Empty</div></body></html>',
                url,
                200,
            )

        if action == "add":
            pid = int((qs.get("pid") or ["0"])[0])
            st = self.state.stock_by_pid.get(pid, "not_found")
            if st == "out_of_stock":
                return (
                    '<html><body><div class="error-heading">Out of Stock</div></body></html>',
                    url,
                    200,
                )
            if st == "not_found":
                return (
                    "<html><body><div>Storefront</div></body></html>",
                    f"{self.state.base_url}/cart.php",
                    200,
                )
            name = self.state.name_by_pid.get(pid, f"DMIT.Special.{pid}")
            price = self.state.price_by_pid.get(pid, "49.90")
            self.state._pending_pid = pid  # type: ignore[attr-defined]
            self.state.selected_cycle = "annually"
            html = f"""<!doctype html>
<html><body>
<form id="frmConfigureProduct">
  <div class="product-title">{name}</div>
  <div class="product-info">1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps</div>
  <select name="billingcycle">
    <option value="annually">{self.state.currency_prefix}{price} {self.state.currency_suffix} Annually</option>
  </select>
  <button type="submit" id="btnCompleteProductConfig">Continue</button>
</form>
</body></html>"""
            return html, url, 200

        if action == "view":
            if not self.state.cart_items:
                return (
                    '<html><body><div class="view-cart-empty">Your Shopping Cart is Empty</div></body></html>',
                    url,
                    200,
                )
            items_html = []
            total_val = "0.00"
            for _pid, title, _cyc, pr in self.state.cart_items:
                total_val = pr
                items_html.append(
                    f'<div class="item"><span class="item-title">{title}</span>'
                    f'<input name="qty[0]" value="1" />'
                    f'<span class="item-price">{self.state.currency_prefix}{pr} {self.state.currency_suffix}</span></div>'
                )
            html = f"""<!doctype html>
<html><body>
  <div class="view-cart-items">{"".join(items_html)}</div>
  <div id="recurring"><div id="recurringAnnually"><span class="cost">{self.state.currency_prefix}{total_val} {self.state.currency_suffix}</span></div></div>
  <div id="totalDueToday">{self.state.currency_prefix}{total_val} {self.state.currency_suffix}</div>
  <a id="checkout" href="/cart.php?a=checkout">Checkout</a>
</body></html>"""
            return html, url, 200

        if action == "checkout":
            total_val = self.state.cart_items[0][3] if self.state.cart_items else "49.90"
            logout_html = '<a href="/logout.php">Logout</a>' if self.state.logged_in else ""
            if self.state.cc_only_gateways:
                gw_html = (
                    '<input type="radio" name="paymentmethod" value="stripe_cc" class="is-credit-card" checked />'
                    '<div id="creditCardInputFields"><input name="ccnumber" /></div>'
                )
            else:
                gw_html = (
                    '<input type="radio" name="paymentmethod" value="stripe_cc" class="is-credit-card" />'
                    '<input type="radio" name="paymentmethod" value="paypal" />'
                    '<input type="radio" name="paymentmethod" value="alipay" />'
                )

            credit_html = ""
            if self.state.full_credit:
                credit_html = (
                    '<span id="spanFullCredit">Available credit balance of $100.00 USD covers full order</span>'
                    '<input type="radio" id="useCreditOnCheckout" name="applycredit" value="1" />'
                    '<input type="radio" id="skipCreditOnCheckout" name="applycredit" value="0" />'
                )
            elif self.state.partial_credit:
                credit_html = (
                    '<span id="spanUseCredit">Partial credit balance of $12.00 USD available</span>'
                    '<input type="radio" id="useCreditOnCheckout" name="applycredit" value="1" />'
                    '<input type="radio" id="skipCreditOnCheckout" name="applycredit" value="0" />'
                )

            html = f"""<!doctype html>
<html><body>
  {logout_html}
  <form id="frmCheckout">
    {gw_html}
    {credit_html}
    <div id="totalCartPrice">{self.state.currency_prefix}{total_val} {self.state.currency_suffix}</div>
    <input type="checkbox" id="accepttos" name="accepttos" />
    <button type="submit" id="btnCompleteOrder">Complete Order</button>
  </form>
</body></html>"""
            return html, url, 200

        return "<html><body>Unknown</body></html>", url, 404


class _FakeCheckoutCtx:
    def __init__(self, browser: FakeWhmcsBrowser) -> None:
        self.browser = browser
        self.state = browser.state

    async def goto(self, url: str, *, timeout_s: float = 20.0) -> RawPageSnapshot:
        return await self.browser.fetch_page(url, timeout_s=timeout_s)

    async def set_value(self, selector: str, value: str) -> bool:
        if "billingcycle" in selector:
            self.state.selected_cycle = value
        return True

    async def set_checked(self, selector: str, checked: bool = True) -> bool:
        if "skipCreditOnCheckout" in selector:
            self.state.skip_credit_checked = checked
        elif "useCreditOnCheckout" in selector:
            self.state.use_credit_checked = checked
        elif "paymentmethod" in selector and 'value="' in selector:
            val = selector.split('value="', 1)[1].split('"', 1)[0]
            if checked:
                self.state.selected_gateway = val
        elif "accepttos" in selector:
            self.state.accept_tos_checked = checked
        return True

    async def click_and_wait_navigation(
        self,
        selector: str,
        *,
        timeout_s: float = 15.0,
    ) -> bool:
        if selector == "#btnCompleteProductConfig":
            pid = getattr(self.state, "_pending_pid", 186)
            name = self.state.name_by_pid.get(pid, f"DMIT.Special.{pid}")
            price = self.state.price_by_pid.get(pid, "49.90")
            self.state.cart_items.append((pid, name, self.state.selected_cycle, price))
            self.state.current_url = f"{self.state.base_url}/cart.php?a=view"
            html, _, _ = self.browser._render_url(self.state.current_url)
            self.state.current_html = html
            return True

        if selector == "#btnCompleteOrder":
            self.state.submit_clicks += 1
            if self.state.fail_on_submit_click:
                raise TimeoutError("Simulated network hang after clicking #btnCompleteOrder")
            inv_id = 880000 + self.state.submit_clicks
            ord_id = 770000 + self.state.submit_clicks
            is_paid = self.state.full_credit and self.state.use_credit_checked
            status_txt = "Paid" if is_paid else "Unpaid"
            self.state.cart_items.clear()
            self.state.current_url = f"{self.state.base_url}/viewinvoice.php?id={inv_id}"
            self.state.current_html = f"""<!doctype html>
<html><body>
  <div class="order-confirmation">Order Number is: <span>{ord_id}</span></div>
  <div class="invoice-status">{status_txt}</div>
  <a href="/viewinvoice.php?id={inv_id}">Invoice #{inv_id}</a>
</body></html>"""
            return True

        return True

    async def click(self, selector: str) -> bool:
        return await self.click_and_wait_navigation(selector)

    async def get_snapshot(self) -> RawPageSnapshot:
        return RawPageSnapshot(
            requested_url=self.state.current_url,
            final_url=self.state.current_url,
            http_status=200,
            title="Order Confirmation",
            html=self.state.current_html,
            elapsed_ms=8,
        )


@pytest.fixture
async def m3_env(tmp_path: Path):
    settings = Settings(
        DATA_DIR=tmp_path / "m3_data",
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD="M3TestPassword!2026",
        DMIT_BASE_URL="http://127.0.0.1:18080",
        BROWSER_AUTO_START=False,
        ENABLE_LIVE_ORDERS=True,
        GLOBAL_DAILY_ORDER_LIMIT=1,
        TELEGRAM_BOT_TOKEN="99887766:AASuperSecretBotTokenForM3Test",
        TELEGRAM_CHAT_ID="-100123456789",
        TELEGRAM_THREAD_ID="42",
        TELEGRAM_ENABLE_COMMANDS=True,
        TELEGRAM_ALLOWED_IDS="777001,777002",
        BARK_URL="https://bark.example.test/SecretBarkKeyM3Test/",
        BARK_LEVEL="timeSensitive",
        WEBHOOK_URL="https://open.feishu.cn/open-apis/bot/v2/hook/SecretFeishuTokenM3",
        WEBHOOK_FORMAT="json",
        NTFY_TOKEN="SecretNtfyBearerTokenM3",
        INBOUND_WEBHOOK_TOKEN="SecretInboundTriggerTokenM3",
    )
    settings.ensure_master_key()
    await run_startup_migrations(settings)
    db = DatabaseManager(settings)
    secret_mgr = SecretManager.from_settings(settings)
    bus = AsyncEventBus()
    async with db.session() as session:
        await seed_database(session, settings, secret_mgr)

    whmcs_state = FakeWhmcsState()
    browser = FakeWhmcsBrowser(whmcs_state)
    checkout = CheckoutOrchestrator(
        db=db,
        browser=browser,
        settings=settings,
        secret_manager=secret_mgr,
        event_bus=bus,
    )
    try:
        yield {
            "settings": settings,
            "db": db,
            "secret_mgr": secret_mgr,
            "bus": bus,
            "whmcs": whmcs_state,
            "browser": browser,
            "checkout": checkout,
        }
    finally:
        await db.dispose()


async def test_checkout_dry_run_full_credit_partial_credit_and_budget_cc_guards(
    m3_env: dict[str, Any],
) -> None:
    checkout: CheckoutOrchestrator = m3_env["checkout"]
    whmcs: FakeWhmcsState = m3_env["whmcs"]
    db: DatabaseManager = m3_env["db"]

    # 1. AC-09.1: dry_run clears residual cart, verifies price & gateway, submits 0 times!
    dry_order = await checkout.enqueue_snipe(
        pid=186,
        mode="dry_run",
        trigger_source="pid_rule",
        max_order_usd="55.00",
    )
    assert dry_order is not None
    assert dry_order.status == "completed"
    assert dry_order.payment_used == "none"
    assert dry_order.total_due_usd == "49.90"
    assert dry_order.gateway_code == "alipay"
    assert whmcs.submit_clicks == 0
    assert whmcs.cart_items == []

    # 2. AC-09.3: Exceeding budget by $0.01 ($50.00 vs $49.99 cap) MUST block submission
    over_order = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="49.89",
    )
    assert over_order is not None
    assert over_order.status == "failed"
    assert whmcs.submit_clicks == 0

    # 3. AC-09.3: Non-USD currency (€49.90 EUR) MUST block submission
    whmcs.currency_prefix = "€"
    whmcs.currency_suffix = "EUR"
    eur_order = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="55.00",
    )
    assert eur_order is not None
    assert eur_order.status == "failed"
    assert "USD" in eur_order.error_detail
    assert whmcs.submit_clicks == 0
    whmcs.currency_prefix = "$"
    whmcs.currency_suffix = "USD"

    # 4. AC-09.3: Only credit-card gateways available when balance insufficient MUST block
    whmcs.cc_only_gateways = True
    whmcs.full_credit = False
    cc_blocked = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="55.00",
    )
    assert cc_blocked is not None
    assert cc_blocked.status == "failed"
    assert whmcs.submit_clicks == 0
    whmcs.cc_only_gateways = False

    # 5. AC-09.2: credit_or_manual with partial balance -> skips credit, selects alipay, extracts viewinvoice.php
    whmcs.full_credit = False
    whmcs.partial_credit = True
    lock_order = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="55.00",
        payment_policy="credit_or_manual",
    )
    assert lock_order is not None
    assert lock_order.status == "completed"
    assert lock_order.payment_used == "manual_invoice"
    assert lock_order.gateway_code == "alipay"
    assert lock_order.is_paid is False
    assert "viewinvoice.php?id=880001" in lock_order.invoice_url
    assert lock_order.dmit_order_id == "770001"
    assert whmcs.skip_credit_checked is True
    assert whmcs.submit_clicks == 1

    # 6. Q-04: Global 24h circuit breaker (GLOBAL_DAILY_ORDER_LIMIT=1) blocks 2nd auto_buy!
    blocked_by_24h = await checkout.enqueue_snipe(
        pid=256,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="55.00",
    )
    assert blocked_by_24h is None
    assert whmcs.submit_clicks == 1

    # Raise daily limit to 5 and test full credit payment (AC-09.2)
    async with db.session() as session:
        await SystemSettingsRepository(
            session, m3_env["secret_mgr"]
        ).set_value("GLOBAL_DAILY_ORDER_LIMIT", "5")

    whmcs.full_credit = True
    credit_order = await checkout.enqueue_snipe(
        pid=256,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="55.00",
        payment_policy="credit_or_manual",
    )
    assert credit_order is not None
    assert credit_order.status == "completed"
    assert credit_order.payment_used == "credit"
    assert credit_order.is_paid is True
    assert whmcs.use_credit_checked is True
    assert whmcs.submit_clicks == 2


async def test_idempotency_post_submit_timeout_and_crash_restart_recovery(
    m3_env: dict[str, Any],
) -> None:
    checkout: CheckoutOrchestrator = m3_env["checkout"]
    whmcs: FakeWhmcsState = m3_env["whmcs"]
    db: DatabaseManager = m3_env["db"]

    async with db.session() as session:
        await SystemSettingsRepository(
            session, m3_env["secret_mgr"]
        ).set_value("GLOBAL_DAILY_ORDER_LIMIT", "5")
        pid_rule = await PidWatchRuleRepository(session).upsert_rule(
            186, mode="auto_buy", status="armed", max_order_usd="55.00"
        )
        rule_id = pid_rule.id

    # Simulate timeout AFTER clicking #btnCompleteOrder -> MUST enter needs_review & block retries (AC-10.2)
    whmcs.fail_on_submit_click = True
    timed_out = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="pid_rule",
        trigger_rule_id=rule_id,
        max_order_usd="55.00",
    )
    assert timed_out is not None
    assert timed_out.status == "needs_review"
    assert whmcs.submit_clicks == 1

    # AC-10.1: Next in_stock poll for PID 186 MUST NOT create a second order while needs_review!
    whmcs.fail_on_submit_click = False
    dup = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="pid_rule",
        trigger_rule_id=rule_id,
        max_order_usd="55.00",
    )
    assert dup is None
    assert whmcs.submit_clicks == 1

    # Simulate another PID 256 crashing mid-submitting and recovering on startup (AC-10.2)
    async with db.session() as session:
        await PidWatchRuleRepository(session).upsert_rule(
            256, mode="auto_buy", status="submitting", max_order_usd="55.00"
        )
        crashed = await OrderRepository(session).create_order(
            idempotency_key="crash-256-key",
            pid=256,
            trigger_source="pid_rule",
            mode="auto_buy",
            status="submitting",
            product_name="LAX.AN4.Pro.FLASH256",
        )
        crashed_id = crashed.id

    recovered = await checkout.recover_interrupted_on_startup()
    assert [o.id for o in recovered] == [crashed_id]
    async with db.session() as session:
        reloaded = await OrderRepository(session).get_by_id(crashed_id)
        assert reloaded is not None and reloaded.status == "needs_review"
        evts = await EventRepository(session).list_events(pid=256)
        assert any("疑似已提交待人工核对" in e.title for e in evts)


async def test_notification_hub_channels_retries_and_secret_redaction(
    m3_env: dict[str, Any],
) -> None:
    db: DatabaseManager = m3_env["db"]
    secret_mgr: SecretManager = m3_env["secret_mgr"]
    settings: Settings = m3_env["settings"]

    captured_requests: list[tuple[str, dict[str, Any], str]] = []
    feishu_fail_remaining = 1

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal feishu_fail_remaining
        url_str = str(request.url)
        raw_body = request.content.decode("utf-8", errors="replace")
        json_body = json.loads(raw_body) if raw_body.startswith("{") else {}
        captured_requests.append((url_str, json_body, raw_body))

        if "api.telegram.org" in url_str:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 101}})
        if "bark.example.test" in url_str:
            return httpx.Response(200, json={"code": 200, "message": "success"})
        if "feishu.cn" in url_str:
            if feishu_fail_remaining > 0:
                feishu_fail_remaining -= 1
                # Return business errcode != 0 containing the raw URL to test redaction! (AC-11.2)
                return httpx.Response(
                    200,
                    json={"code": 9499, "msg": f"rate limited on {url_str}"},
                )
            return httpx.Response(200, json={"code": 0, "msg": "ok"})
        if "ntfy.example.test" in url_str:
            auth_hdr = request.headers.get("Authorization", "")
            assert auth_hdr.startswith(("Bearer ", "Basic "))
            # Verify RFC 2047 UTF-8 Title header preserves Chinese test title
            title_hdr = request.headers.get("Title", "")
            assert title_hdr.startswith("=?UTF-8?B?")
            if "/unauth-topic" in url_str:
                return httpx.Response(
                    401,
                    json={"code": 40101, "http": 401, "error": "unauthorized"},
                )
            return httpx.Response(
                200,
                json={"id": "abc", "event": "message", "topic": "dmit-topic"},
            )
        return httpx.Response(500, text="unexpected host")

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    hub = NotificationHub(
        db,
        secret_mgr,
        http_client=mock_client,
        base_retry_delay_s=5,
        max_attempts=5,
    )
    try:
        now = int(time.time())
        async with db.session() as session:
            order = await OrderRepository(session).create_order(
                idempotency_key="notify-ord-1",
                pid=186,
                trigger_source="pid_rule",
                mode="auto_buy",
                status="completed",
                product_name="LAX.AN4.Pro.MALIBU",
                total_due_usd="49.90",
            )
            order.invoice_url = "https://www.dmit.io/viewinvoice.php?id=99001"
            evt = await EventRepository(session).create_event(
                kind="snipe_order",
                severity="critical",
                pid=186,
                order_id=order.id,
                title="抢购锁单成功 · LAX.AN4.Pro.MALIBU",
                message="请立即完成付款",
                action_url="https://www.dmit.io/viewinvoice.php?id=99001",
                channels=["telegram", "bark", "webhook"],
                ts=now,
            )
            evt_id = evt.id

        # First sweep: Telegram & Bark succeed; Feishu returns code=9499 -> scheduled for retry!
        await hub.process_due_deliveries(now=now)

        async with db.session() as session:
            evt_loaded = await session.get(type(evt), evt_id)
            assert evt_loaded is not None
            by_ch = {d.channel: d for d in evt_loaded.deliveries}
            assert by_ch["telegram"].status == "sent"
            assert by_ch["bark"].status == "sent"
            assert by_ch["webhook"].status == "pending"
            assert by_ch["webhook"].attempts == 1
            assert by_ch["webhook"].next_retry_at == now + 5
            # AC-11.2: Zero secret leak in error_summary!
            assert settings.WEBHOOK_URL not in by_ch["webhook"].error_summary
            assert "SecretFeishuTokenM3" not in by_ch["webhook"].error_summary

        # Verify TG inline payment button + message_thread_id & Bark timeSensitive + click url (AC-11.1)
        tg_req = next(r for r in captured_requests if "api.telegram.org" in r[0])
        assert tg_req[1]["message_thread_id"] == 42
        kb = tg_req[1]["reply_markup"]["inline_keyboard"]
        assert kb[0][0]["url"] == "https://www.dmit.io/viewinvoice.php?id=99001"

        bark_req = next(r for r in captured_requests if "bark.example.test" in r[0])
        assert bark_req[1]["level"] == "timeSensitive"
        assert bark_req[1]["group"] == "DMIT"
        assert bark_req[1]["url"] == "https://www.dmit.io/viewinvoice.php?id=99001"

        # Second sweep after backoff expires: Feishu succeeds!
        await hub.process_due_deliveries(now=now + 6)
        async with db.session() as session:
            evt_loaded2 = await session.get(type(evt), evt_id)
            assert evt_loaded2 is not None
            by_ch2 = {d.channel: d for d in evt_loaded2.deliveries}
            assert by_ch2["webhook"].status == "sent"
            assert by_ch2["webhook"].attempts == 2

        # Also test ntfy webhook receipt validation via send_test("webhook")
        async with db.session() as session:
            s_repo = SystemSettingsRepository(session, secret_mgr)
            await s_repo.set_value("WEBHOOK_URL", "https://ntfy.example.test/dmit-topic")
            await s_repo.set_value("WEBHOOK_FORMAT", "ntfy")
            # Double-prefixed "Bearer ..." token must be normalized cleanly without "Bearer Bearer"
            await s_repo.set_value("NTFY_TOKEN", f"Bearer {settings.NTFY_TOKEN}")

        test_res = await hub.send_test("webhook")
        assert test_res["ok"] is True

        # Bare ntfy server origin without /<topic> MUST raise a clear Chinese guidance error (not opaque HTTP 400)
        async with db.session() as session:
            s_repo = SystemSettingsRepository(session, secret_mgr)
            await s_repo.set_value("WEBHOOK_URL", "https://ntfy.example.test")

        from backend.infra.notify.adapters import NotificationDeliveryError

        with pytest.raises(NotificationDeliveryError) as missing_topic_exc:
            await hub.send_test("webhook")
        assert "缺少主题名" in str(missing_topic_exc.value)
        assert "ntfy.example.test" not in str(missing_topic_exc.value)

        # ntfy HTTP 401 surfaces expired/invalid token guidance while redacting raw token & URL
        async with db.session() as session:
            s_repo = SystemSettingsRepository(session, secret_mgr)
            await s_repo.set_value("WEBHOOK_URL", "https://ntfy.example.test/unauth-topic")
            await s_repo.set_value("NTFY_TOKEN", "tk_expiredtoken1234567890")

        with pytest.raises(NotificationDeliveryError) as unauth_exc:
            await hub.send_test("webhook")
        assert "HTTP 401" in str(unauth_exc.value)
        assert "NTFY_TOKEN" in str(unauth_exc.value)
        assert "tk_expiredtoken1234567890" not in str(unauth_exc.value)
    finally:
        await hub.stop()
        await mock_client.aclose()


async def test_telegram_bot_whitelist_forwarded_link_and_m3_rest_apis(
    m3_env: dict[str, Any],
) -> None:
    db: DatabaseManager = m3_env["db"]
    settings: Settings = m3_env["settings"]
    secret_mgr: SecretManager = m3_env["secret_mgr"]
    bus: AsyncEventBus = m3_env["bus"]
    browser: FakeWhmcsBrowser = m3_env["browser"]
    checkout: CheckoutOrchestrator = m3_env["checkout"]

    tg_outbox: list[tuple[str, dict[str, Any]]] = []

    def _tg_handler(request: httpx.Request) -> httpx.Response:
        tg_outbox.append((str(request.url), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ok": True, "result": True})

    tg_client = httpx.AsyncClient(transport=httpx.MockTransport(_tg_handler))
    bot = TelegramBotController(
        db=db,
        settings=settings,
        secret_manager=secret_mgr,
        browser=browser,
        checkout=checkout,
        event_bus=bus,
        http_client=tg_client,
    )

    try:
        # 1. AC-12.1: Non-whitelisted user_id=999999 MUST be silently rejected & audited
        unauth_res = await bot.handle_update(
            {
                "update_id": 1,
                "message": {
                    "from": {"id": 999999},
                    "chat": {"id": 999999},
                    "text": "/status",
                },
            }
        )
        assert unauth_res["authorized"] is False
        assert tg_outbox == []
        async with db.session() as session:
            audit_evts = await EventRepository(session).list_events(kind="system")
            assert any("未授权 Telegram" in e.title for e in audit_evts)

        # 2. AC-12.2: Whitelisted user forwards message containing dmit.io/cart.php?a=add&pid=256
        fwd_res = await bot.handle_update(
            {
                "update_id": 2,
                "message": {
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "快抢新补货！https://www.dmit.io/cart.php?a=add&pid=256",
                },
            }
        )
        assert fwd_res["handled"] is True
        assert fwd_res["pid"] == 256
        assert len(tg_outbox) == 1
        sent_msg = tg_outbox[0][1]
        assert "LAX.AN4.Pro.FLASH256" in sent_msg["text"]
        inline_btns = sent_msg["reply_markup"]["inline_keyboard"]
        snipe_cb_data = inline_btns[0][1]["callback_data"]
        assert snipe_cb_data.startswith("snipe:256:")

        # 3. AC-12.2: Whitelisted user clicks inline `[⚡ 按参考价+5%自动抢购]` callback -> locks order!
        t0 = time.perf_counter()
        cb_res = await bot.handle_update(
            {
                "update_id": 3,
                "callback_query": {
                    "id": "cbq-100",
                    "from": {"id": 777001},
                    "message": {"chat": {"id": 777001}},
                    "data": snipe_cb_data,
                },
            }
        )
        assert (time.perf_counter() - t0) < 3.0
        assert cb_res["handled"] is True
        assert cb_res["order_id"] is not None

        # 3b. Telegram /pause & /resume global monitoring commands (Issue #1)
        pause_cmd_res = await bot.handle_update(
            {
                "update_id": 4,
                "message": {
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/pause",
                },
            }
        )
        assert pause_cmd_res["handled"] is True
        assert pause_cmd_res["command"] == "pause"
        assert "已暂停全局后台自动监控轮询" in tg_outbox[-1][1]["text"]

        status_paused_res = await bot.handle_update(
            {
                "update_id": 5,
                "message": {
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/status",
                },
            }
        )
        assert status_paused_res["handled"] is True
        assert "已手动暂停" in tg_outbox[-1][1]["text"]

        resume_cmd_res = await bot.handle_update(
            {
                "update_id": 6,
                "message": {
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/resume",
                },
            }
        )
        assert resume_cmd_res["handled"] is True
        assert resume_cmd_res["command"] == "resume"
        assert "已恢复全局后台自动监控轮询" in tg_outbox[-1][1]["text"]

        # 4. Verify M3 REST APIs (orders, reset, events, masked settings, backup export/import, inbound trigger)
        api_app = FastAPI()
        install_error_handlers(api_app)
        api_app.state.settings = settings
        api_app.state.db = db
        api_app.state.secret_manager = secret_mgr
        api_app.state.event_bus = bus
        api_app.state.browser = browser
        api_app.state.checkout = checkout
        api_app.include_router(orders_router)
        api_app.include_router(settings_router)
        api_app.include_router(triggers_router)

        admin_cookie = secret_mgr.create_session("admin")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app),
            base_url="http://testserver",
            cookies={SESSION_COOKIE_NAME: admin_cookie},
        ) as client:
            # AC-14.1: GET /api/v1/settings must NEVER contain any plaintext secret
            s_resp = await client.get("/api/v1/settings")
            assert s_resp.status_code == 200
            raw_settings_json = s_resp.text
            for secret in (
                settings.TELEGRAM_BOT_TOKEN,
                settings.BARK_URL,
                settings.WEBHOOK_URL,
                settings.NTFY_TOKEN,
                settings.INBOUND_WEBHOOK_TOKEN,
                settings.ADMIN_PASSWORD,
            ):
                assert secret not in raw_settings_json

            # PATCH /api/v1/settings enforces SNIPE_POLL_SECONDS >= 15 and allows updating daily limit
            bad_patch = await client.patch(
                "/api/v1/settings", json={"SNIPE_POLL_SECONDS": 10}
            )
            assert bad_patch.status_code == 422

            ok_patch = await client.patch(
                "/api/v1/settings",
                json={"settings": {"GLOBAL_DAILY_ORDER_LIMIT": 5}},
            )
            assert ok_patch.status_code == 200

            # PATCH /api/v1/settings rejects bare ntfy origin missing /<topic> without clobbering existing WEBHOOK_URL
            bare_ntfy_patch = await client.patch(
                "/api/v1/settings",
                json={
                    "WEBHOOK_FORMAT": "ntfy",
                    "WEBHOOK_URL": "https://notice.example.test",
                },
            )
            assert bare_ntfy_patch.status_code == 422
            assert "主题路径" in bare_ntfy_patch.text

            # GET /api/v1/orders & POST /api/v1/orders/{id}/reset
            ord_resp = await client.get("/api/v1/orders")
            assert ord_resp.status_code == 200
            assert ord_resp.json()["total"] >= 1
            first_order_id = ord_resp.json()["items"][0]["id"]

            rst_resp = await client.post(f"/api/v1/orders/{first_order_id}/reset")
            assert rst_resp.status_code == 200
            assert rst_resp.json()["ok"] is True

            # GET /api/v1/events includes rss_feed_path with feed_token
            ev_resp = await client.get("/api/v1/events")
            assert ev_resp.status_code == 200
            assert ev_resp.json()["rss_feed_path"].startswith("/feed.xml?token=")

            # GET /api/v1/backup/export & POST /api/v1/backup/import (zero secrets exported)
            exp_resp = await client.get("/api/v1/backup/export")
            assert exp_resp.status_code == 200
            backup_data = exp_resp.json()
            assert "products" in backup_data and "pid_rules" in backup_data
            assert settings.TELEGRAM_BOT_TOKEN not in exp_resp.text

            imp_resp = await client.post("/api/v1/backup/import", json=backup_data)
            assert imp_resp.status_code == 200
            assert imp_resp.json()["ok"] is True

            # POST /api/v1/triggers/snipe requires X-Trigger-Token
            unauth_trig = await client.post(
                "/api/v1/triggers/snipe",
                json={"pid": 186},
                headers={"X-Trigger-Token": "wrong-token"},
            )
            assert unauth_trig.status_code == 401

            # Without max_order_usd -> defaults safely to watch_only immediate probe
            watch_trig = await client.post(
                "/api/v1/triggers/snipe",
                json={"url": "https://www.dmit.io/cart.php?a=add&pid=186"},
                headers={"X-Trigger-Token": settings.INBOUND_WEBHOOK_TOKEN},
            )
            assert watch_trig.status_code == 200
            assert watch_trig.json()["effective_action"] == "watch_only"

            # With max_order_usd -> triggers budgeted auto_buy checkout!
            buy_trig = await client.post(
                "/api/v1/triggers/snipe",
                json={"pid": 186, "action": "auto_buy", "max_order_usd": "55.00"},
                headers={"X-Trigger-Token": settings.INBOUND_WEBHOOK_TOKEN},
            )
            assert buy_trig.status_code == 200
            assert buy_trig.json()["effective_action"] == "auto_buy"
            assert buy_trig.json()["order"]["status"] == "completed"
    finally:
        await bot.stop()
        await tg_client.aclose()


async def test_seed_repairs_truncated_four_digit_prices_and_checkout_recovers_external_gateway_invoice(
    tmp_path: Path,
) -> None:
    """Verify startup DB repair of truncated 4-digit prices & external payment gateway redirect invoice recovery."""
    from backend.infra.db.models import ProductModel

    settings = Settings(
        DATA_DIR=tmp_path / "repair_data",
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD="RepairTestPassword!2026",
        DMIT_BASE_URL="http://127.0.0.1:18080",
        BROWSER_AUTO_START=False,
        ENABLE_LIVE_ORDERS=True,
        GLOBAL_DAILY_ORDER_LIMIT=5,
    )
    settings.ensure_master_key()
    await run_startup_migrations(settings)
    db = DatabaseManager(settings)
    secret_mgr = SecretManager.from_settings(settings)

    try:
        # 1. Insert a corrupted product row simulating old regex bug ($1798.80 truncated to 179.00, score 94)
        async with db.session() as session:
            session.add(
                ProductModel(
                    pid=125,
                    name="HKG.AN5.Pro.MINI",
                    is_special=True,
                    probe_tier="watchlist",
                    stock_status="in_stock",
                    region_code="HKG",
                    line_tier="pro",
                    cpu_cores=4.0,
                    ram_gb=4.0,
                    disk_gb=80.0,
                    traffic_gb=1500.0,
                    port_gbps=1.0,
                    raw_specs="4 vCPU · 4 GB RAM · 80 GB SSD · 1500 GB · 1 Gbps",
                    cycles_json=json.dumps(
                        {
                            "monthly": {
                                "cycle": "monthly",
                                "raw_label": "$149.90 USD Monthly",
                                "order_usd": "149.90",
                                "annual_usd": "1798.80",
                            },
                            "annually": {
                                "cycle": "annually",
                                "raw_label": "$1798.80 USD Annually",
                                "order_usd": "179.00",
                                "annual_usd": "179.00",
                            },
                        }
                    ),
                    min_annual_usd=179.0,
                    best_cycle="annually",
                    value_score=94,
                    value_grade="S",
                )
            )

        # Running seed_database MUST repair PID 125 back to $1798.80 and downgrade its inflated score!
        async with db.session() as session:
            seed_res = await seed_database(session, settings, secret_mgr)
            assert 125 in seed_res["repaired_cycle_pids"]

        async with db.session() as session:
            p125 = await session.get(ProductModel, 125)
            assert p125 is not None
            repaired_cycles = json.loads(p125.cycles_json)
            assert repaired_cycles["annually"]["order_usd"] == "1798.80"
            assert repaired_cycles["annually"]["annual_usd"] == "1798.80"
            assert p125.min_annual_usd == 1798.80
            assert p125.value_score < 60
            assert p125.value_grade == "C"

        # 2. Simulate DMIT dmit_cart_2020 checkout redirecting to external Alipay URL after #btnCompleteOrder
        class _ExternalRedirectBrowser(FakeWhmcsBrowser):
            def _render_url(self, url: str) -> tuple[str, str, int]:
                parsed = urlsplit(url)
                qs = parse_qs(parsed.query)
                if parsed.path == "/clientarea.php" and (qs.get("action") or [""])[0] == "invoices":
                    return (
                        """<html><body><table><tbody>
                        <tr onclick="clickableSafeRedirect(event, 'viewinvoice.php?id=991234', false)">
                          <td>991234</td><td>$49.90 USD</td><td><span class="status status-unpaid">Unpaid</span></td>
                        </tr>
                        </tbody></table></body></html>""",
                        url,
                        200,
                    )
                if (qs.get("a") or [""])[0] == "view" and self.state.cart_items:
                    _pid, title, _cyc, pr = self.state.cart_items[0]
                    return (
                        f"""<html><body>
                        <div class="view-cart-box">
                          <div class="product-name">{title}<div class="btns"><a href="/cart.php?a=confproduct&i=0">Edit</a></div></div>
                          <div class="cart-box-bottom"><div class="cart-box-price"><div class="price-text">${pr} USD Annually</div></div></div>
                        </div>
                        <div class="view-cart-items"></div>
                        <span id="recurring"><span id="recurringAnnually"><span class="cost">${pr} USD</span> Annually</span></span>
                        <span class="hidden" id="totalDueToday">${pr} USD</span>
                        <a id="checkout" href="/cart.php?a=checkout">Checkout</a>
                        </body></html>""",
                        url,
                        200,
                    )
                if (qs.get("a") or [""])[0] == "checkout":
                    pr = self.state.cart_items[0][3] if self.state.cart_items else "49.90"
                    return (
                        f"""<html><body><a href="/logout.php">Logout</a>
                        <form id="frmCheckout">
                          <input type="radio" name="paymentmethod" value="stripe_next" />
                          <input type="radio" name="paymentmethod" value="antom_alipay_cn" />
                          <input type="radio" name="paymentmethod" value="banktransfer" />
                          <span class="hidden" id="totalDueToday">${pr} USD</span>
                          <input type="checkbox" id="accepttos" name="accepttos" />
                          <button type="submit" id="btnCompleteOrder">Complete Order</button>
                        </form></body></html>""",
                        url,
                        200,
                    )
                return super()._render_url(url)

            async def run_exclusive_checkout(self, task_fn: Callable[[Any], Any]) -> dict[str, Any]:
                base_ctx = _FakeCheckoutCtx(self)
                orig_click = base_ctx.click_and_wait_navigation

                async def _redir_click(selector: str, *, timeout_s: float = 15.0) -> bool:
                    if selector == "#btnCompleteOrder":
                        self.state.submit_clicks += 1
                        self.state.cart_items.clear()
                        self.state.current_url = "https://payment.antom.com/checkout/pay?token=xyz"
                        self.state.current_html = "<html><body>Scan Alipay QR Code</body></html>"
                        return True
                    return await orig_click(selector, timeout_s=timeout_s)

                base_ctx.click_and_wait_navigation = _redir_click  # type: ignore[method-assign]
                return await task_fn(base_ctx)

        whmcs_state = FakeWhmcsState(partial_credit=False, full_credit=False)
        ext_browser = _ExternalRedirectBrowser(whmcs_state)
        checkout = CheckoutOrchestrator(
            db=db,
            browser=ext_browser,
            settings=settings,
            secret_manager=secret_mgr,
            event_bus=AsyncEventBus(),
        )
        order = await checkout.enqueue_snipe(
            pid=186,
            mode="auto_buy",
            trigger_source="tg_command",
            max_order_usd="55.00",
        )
        assert order is not None
        assert order.status == "completed"
        assert order.gateway_code == "antom_alipay_cn"
        assert order.dmit_invoice_id == "991234"
        assert order.invoice_url == "http://127.0.0.1:18080/viewinvoice.php?id=991234"
        assert whmcs_state.selected_gateway == "antom_alipay_cn"
    finally:
        await db.dispose()

