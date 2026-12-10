"""Full-Stack Assembled FastAPI Application Integration Test (`backend.main:create_app`).

Tests M1 + M2 + M3 + M4 (`frontend/dist` SPA + CSP) wired together through `create_app()` lifespan:
- Startup interrupted `submitting` order recovery -> `needs_review` + critical alert (AC-10.2)
- Single-port React SPA hosting (`/`, `/rules`, `/orders`, `/events`, `/settings`, `/favicon.svg`, `/assets/*`) + CSP & JSON 404 on `/api/*`
- Login -> Dashboard -> Direct Probe -> Value Preset & Simulator -> Settings runtime hot-update -> Inbound Webhook Auto-Buy Checkout -> Orders & Reset -> Events & `/feed.xml` RSS -> Backup Export/Import.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

from backend.config import Settings
from backend.core.security import SecretManager
from backend.core.types import RawPageSnapshot
from backend.infra.db import (
    DatabaseManager,
    OrderRepository,
    PidWatchRuleRepository,
    run_startup_migrations,
    seed_database,
)
from backend.main import DEFAULT_FRONTEND_DIST, create_app

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"


def _fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


class FakeCheckoutTabContext:
    """Simulates multi-step WHMCS DOM transitions inside `run_exclusive_checkout`."""

    def __init__(self, adapter: FullStackFakeBrowser) -> None:
        self.adapter = adapter
        self.current_url = adapter.dmit_base_url
        self.current_html = ""
        self.cart_has_item = False
        self.skip_credit = False

    async def goto(self, url: str, *, timeout_s: float = 20.0) -> RawPageSnapshot:
        _ = timeout_s
        self.current_url = url
        if "a=empty" in url:
            self.cart_has_item = False
            self.current_html = _fixture("cart_view_empty.html")
        elif "a=add&pid=186" in url:
            self.current_html = _fixture("pid_in_stock_malibu.html")
        elif "a=view" in url:
            self.current_html = (
                _fixture("cart_view_populated.html")
                if self.cart_has_item
                else _fixture("cart_view_empty.html")
            )
        elif "a=checkout" in url:
            self.current_html = _fixture("checkout_partial_credit.html")
        else:
            self.current_html = "<html></html>"
        return RawPageSnapshot(url, url, 200, "DMIT Cart", self.current_html, 15)

    async def get_snapshot(self, *, requested_url: str = "") -> RawPageSnapshot:
        return RawPageSnapshot(
            requested_url or self.current_url,
            self.current_url,
            200,
            "DMIT Cart",
            self.current_html,
            10,
        )

    async def set_value(self, selector: str, value: str) -> bool:
        _ = (selector, value)
        return True

    async def set_checked(self, selector: str, checked: bool = True) -> bool:
        if "skipCreditOnCheckout" in selector and checked:
            self.skip_credit = True
        return True

    async def click(self, selector: str) -> bool:
        if "btnCompleteProductConfig" in selector:
            self.cart_has_item = True
            self.current_url = f"{self.adapter.dmit_base_url}/cart.php?a=view&language=english"
            self.current_html = _fixture("cart_view_populated.html")
            return True
        if "btnCompleteOrder" in selector:
            self.cart_has_item = False
            self.current_url = f"{self.adapter.dmit_base_url}/cart.php?a=complete"
            self.current_html = _fixture("order_confirmation_unpaid.html")
            return True
        return True


class FullStackFakeBrowser:
    """Offline fake BrowserDriverAdapter for full-stack create_app() integration tests."""

    def __init__(self, base_url: str = "http://127.0.0.1:19888") -> None:
        self.dmit_base_url = base_url.rstrip("/")
        self.is_running = False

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
        _ = (priority, timeout_s)
        if "pid=186" in url:
            return RawPageSnapshot(
                url,
                url,
                200,
                "Configure MALIBU",
                _fixture("pid_in_stock_malibu.html"),
                24,
            )
        return RawPageSnapshot(
            url,
            f"{self.dmit_base_url}/cart.php",
            200,
            "Out of Stock",
            _fixture("pid_out_of_stock.html"),
            18,
        )

    async def run_exclusive_checkout(
        self,
        task_fn: Callable[[Any], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        ctx = FakeCheckoutTabContext(self)
        return await task_fn(ctx)

    async def inspect_account(self) -> dict[str, Any]:
        return {
            "health_status": "healthy",
            "logged_in": True,
            "masked_email": "al***@example.com",
            "credit_balance_usd": "12.50",
            "cart_item_count": 0,
            "available_gateways": ["wechat", "stripe", "cryptomus"],
            "cf_ray": "",
        }

    async def open_visible_takeover(
        self,
        target_url: str = "https://www.dmit.io/clientarea.php",
    ) -> str:
        _ = target_url
        return "local_window"


async def _preseed_interrupted_order(cfg: Settings) -> int:
    """Pre-populate an interrupted `submitting` order before app boot to verify startup recovery (AC-10.2)."""
    cfg.ensure_master_key()
    await run_startup_migrations(cfg)
    db = DatabaseManager(cfg)
    secret_mgr = SecretManager.from_settings(cfg)
    try:
        async with db.session() as session:
            await seed_database(session, cfg, secret_mgr)
            await PidWatchRuleRepository(session).upsert_rule(
                183,
                mode="auto_buy",
                status="submitting",
                max_order_usd="40.00",
            )
            order = await OrderRepository(session).create_order(
                idempotency_key="crash-test-pid-183",
                pid=183,
                product_name="LAX.AN4.Pro.WEE",
                trigger_source="pid_rule",
                mode="auto_buy",
                status="submitting",
                billing_cycle="annually",
                total_due_usd="36.90",
            )
            return order.id
    finally:
        await db.dispose()


async def test_fullstack_create_app_lifespan_spa_and_end_to_end_journey(
    tmp_path: Path,
) -> None:
    cfg = Settings(
        DATA_DIR=tmp_path / "data",
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD="FullStackPassword!2026",
        INBOUND_WEBHOOK_TOKEN="fullstack-inbound-secret-2026",
        DMIT_BASE_URL="http://127.0.0.1:19888",
        BROWSER_AUTO_START=True,
        SCHEDULER_AUTO_START=False,
        NOTIFICATION_HUB_AUTO_START=True,
        TELEGRAM_AUTO_START=False,
        ENABLE_LIVE_ORDERS=False,
    )
    crashed_order_id = await _preseed_interrupted_order(cfg)

    fake_browser = FullStackFakeBrowser(cfg.DMIT_BASE_URL)
    app = create_app(cfg, browser_engine=fake_browser)

    with TestClient(app) as client:
        # 1. Health check
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"ok": True, "db": "ok", "browser": "healthy"}

        # 2. Single-port React SPA hosting + strict offline CSP headers (DEC-05, AC-13.2)
        if (DEFAULT_FRONTEND_DIST / "index.html").is_file():
            for ui_route in ("/", "/rules", "/orders", "/events", "/settings"):
                ui_resp = client.get(ui_route)
                assert ui_resp.status_code == 200
                assert "<!doctype html>" in ui_resp.text.lower()
                csp = ui_resp.headers.get("content-security-policy", "")
                assert "default-src 'self'" in csp
                assert "https://fonts.googleapis.com" not in csp
                assert ui_resp.headers.get("x-content-type-options") == "nosniff"

            fav = client.get("/favicon.svg")
            assert fav.status_code == 200

        # Unknown /api/* paths MUST return JSON 404 (never SPA index.html)
        api_404 = client.get("/api/v1/nonexistent-endpoint")
        assert api_404.status_code == 404
        assert api_404.json()["error"]["code"] == "NOT_FOUND"

        # 3. Admin Login
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "FullStackPassword!2026"},
        )
        assert login.status_code == 200
        assert login.json() == {"authenticated": True, "username": "admin"}

        # 4. Dashboard & AC-10.2 Startup Interrupted Order Recovery verification
        dash0 = client.get("/api/v1/dashboard").json()
        assert dash0["limits"]["live_orders_enabled"] is False
        assert dash0["limits"]["global_daily_order_limit"] == 1
        assert any("疑似已提交待人工核对" in e["title"] for e in dash0["recent_events"])

        orders0 = client.get("/api/v1/orders").json()
        recovered_order = next(o for o in orders0["items"] if o["id"] == crashed_order_id)
        assert recovered_order["status"] == "needs_review"

        # Reset the needs_review order -> re-arms PID 183 rule
        reset_resp = client.post(f"/api/v1/orders/{crashed_order_id}/reset")
        assert reset_resp.status_code == 200
        assert reset_resp.json()["rearmed_rule"]["status"] == "armed"

        # 5. Instant Direct Probe on PID 186 (MALIBU) + Value Rule Preset + Simulator
        probe186 = client.post("/api/v1/products/186/probe")
        assert probe186.status_code == 200
        assert probe186.json()["stock_status"] == "in_stock"
        assert probe186.json()["value_score"] >= 90

        create_vr = client.post(
            "/api/v1/value-rules",
            json={"preset_code": "lax_pro_god", "action": "notify_only"},
        )
        assert create_vr.status_code == 200

        sim = client.post(
            "/api/v1/value-rules/simulate",
            json={
                "scope": "special_and_new",
                "regions": ["LAX"],
                "tiers": ["pro"],
                "min_value_score": 85,
                "max_annual_usd": "55.00",
                "max_order_usd": "55.00",
                "preferred_cycles": ["annually"],
            },
        )
        assert sim.status_code == 200
        assert 186 in {m["pid"] for m in sim.json()["matched"]}

        # 6. Runtime Settings Hot-Update (ENABLE_LIVE_ORDERS=true, GLOBAL_DAILY_ORDER_LIMIT=3, SNIPE_POLL_SECONDS=25)
        patch_cfg = client.patch(
            "/api/v1/settings",
            json={
                "ENABLE_LIVE_ORDERS": True,
                "GLOBAL_DAILY_ORDER_LIMIT": 3,
                "SNIPE_POLL_SECONDS": 25,
            },
        )
        assert patch_cfg.status_code == 200
        # Ensure encrypted secrets remain masked in PATCH response (AC-14.1)
        raw_settings_dump = str(patch_cfg.json())
        assert "fullstack-inbound-secret-2026" not in raw_settings_dump

        dash1 = client.get("/api/v1/dashboard").json()
        assert dash1["limits"]["live_orders_enabled"] is True
        assert dash1["limits"]["global_daily_order_limit"] == 3
        assert dash1["scheduler"]["snipe_poll_seconds"] == 25

        # 7. Inbound Webhook Trigger -> Live Auto-Buy Checkout -> Partial Credit Fallback to Manual Invoice (AC-09.2)
        trig = client.post(
            "/api/v1/triggers/snipe",
            headers={"X-Trigger-Token": "fullstack-inbound-secret-2026"},
            json={
                "url": "https://www.dmit.io/cart.php?a=add&pid=186",
                "action": "auto_buy",
                "max_order_usd": "55.00",
                "preferred_cycles": ["annually"],
                "payment_policy": "credit_or_manual",
            },
        )
        assert trig.status_code == 200
        trig_body = trig.json()
        assert trig_body["effective_action"] == "auto_buy"
        assert trig_body["order"] is not None
        assert trig_body["order"]["status"] == "completed"
        assert trig_body["order"]["payment_used"] == "manual_invoice"
        assert trig_body["order"]["gateway_code"] == "wechat"
        assert "viewinvoice.php?id=776655" in trig_body["order"]["invoice_url"]

        # 8. Events & Read-Only RSS 2.0 Feed
        evts = client.get("/api/v1/events").json()
        assert len(evts["items"]) >= 2
        rss_resp = client.get(evts["rss_feed_path"])
        assert rss_resp.status_code == 200
        assert ET.fromstring(rss_resp.text).tag == "rss"

        # 9. Backup Export & Import Round-Trip
        exported = client.get("/api/v1/backup/export").json()
        assert len(exported["products"]) >= 11
        imp = client.post("/api/v1/backup/import", json=exported)
        assert imp.status_code == 200
        assert imp.json()["ok"] is True

        # 10. Global Monitoring Pause / Resume API + Persistence across restarts (Issue #1)
        pause_resp = client.post("/api/v1/scheduler/pause")
        assert pause_resp.status_code == 200
        pause_body = pause_resp.json()
        assert pause_body["ok"] is True
        assert pause_body["paused"] is True
        assert pause_body["user_paused"] is True
        assert pause_body["gate_paused"] is False

        sched_status = client.get("/api/v1/scheduler/status").json()
        assert sched_status["paused"] is True
        assert sched_status["user_paused"] is True

        dash_paused = client.get("/api/v1/dashboard").json()
        assert dash_paused["scheduler"]["paused"] is True
        assert dash_paused["scheduler"]["user_paused"] is True
        assert any("已手动暂停全局自动监控轮询" in e["title"] for e in dash_paused["recent_events"])

        # Verify paused scheduler executes 0 automated probes while preserving rules
        sched_instance = app.state.scheduler
        assert await sched_instance.run_snipe_cycle() == []
        assert (await sched_instance.frontier_explorer.explore_fast_slice())["skipped"] is True
        assert (await sched_instance.announcement_extractor.poll_announcements())["skipped"] is True
        assert (await sched_instance.run_catalog_cycle())["skipped"] is True

    # Verify pause state persists across application restart against the same DATA_DIR
    restarted_app = create_app(cfg, browser_engine=fake_browser)
    with TestClient(restarted_app) as client2:
        login2 = client2.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "FullStackPassword!2026"},
        )
        assert login2.status_code == 200
        dash_after_restart = client2.get("/api/v1/dashboard").json()
        assert dash_after_restart["scheduler"]["paused"] is True
        assert dash_after_restart["scheduler"]["user_paused"] is True

        resume_resp = client2.post("/api/v1/scheduler/resume")
        assert resume_resp.status_code == 200
        resume_body = resume_resp.json()
        assert resume_body["ok"] is True
        assert resume_body["paused"] is False
        assert resume_body["user_paused"] is False

        dash_resumed = client2.get("/api/v1/dashboard").json()
        assert dash_resumed["scheduler"]["paused"] is False
        assert dash_resumed["scheduler"]["user_paused"] is False
        assert any("已恢复全局自动监控轮询" in e["title"] for e in dash_resumed["recent_events"])
