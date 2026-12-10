"""M2 Integration Tests: SessionGuard, TieredScheduler, FrontierExplorer, AnnouncementExtractor,
Auth, SSE Stream, RSS 2.0 Feed, Products/Rules/Simulator REST APIs, and noVNC Auth Reverse Proxy.

100% offline & deterministic (zero external requests to dmit.io).
Covers AC-02.1, AC-02.2, AC-03.3, AC-04.1, AC-04.2, AC-05.1, AC-05.2, AC-06.1, AC-08.1, AC-08.2, Q-01, Q-02.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import random
import re
import threading
import time
from typing import Any
from unittest.mock import AsyncMock
import xml.etree.ElementTree as ET

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest
import websockets

from backend.api import auth, browser, products, rules, stream
from backend.api.deps import install_error_handlers, require_trigger_token
from backend.config import Settings
from backend.core.events import AsyncEventBus
from backend.core.security import SecretManager
from backend.core.types import RawPageSnapshot
from backend.infra.db.engine import DatabaseManager, run_startup_migrations
from backend.infra.db.repositories import (
    BrowserSessionRepository,
    EventRepository,
    ProductRepository,
    SystemSettingsRepository,
    ValueSnipeRuleRepository,
)
from backend.infra.db.seed import seed_database
from backend.services.scheduler import TieredScheduler, compute_jittered_interval
from backend.services.session_guard import SessionGuard

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"


def _fixture_text(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


class FakeWhmcsBrowserAdapter:
    """Deterministic in-memory BrowserDriverAdapter tracking concurrency and request log."""

    def __init__(self, base_url: str = "http://127.0.0.1:19999") -> None:
        self.base_url = base_url.rstrip("/")
        self.is_running = True
        self.gated = False
        self.logged_in = True
        self.credit_balance_usd = "68.40"
        self.masked_email = "al***@example.com"
        self.takeover_mode = "novnc"

        self.pid_pages: dict[int, tuple[int, str, str]] = {}
        self.announcements_rss = "<rss><channel></channel></rss>"
        self.announcements_html = "<html><body>No promos</body></html>"
        self.pricing_html = "<html><body></body></html>"

        self.fetch_urls: list[str] = []
        self.active_fetches = 0
        self.max_concurrent_fetches = 0

    def set_pid_in_stock(
        self,
        pid: int,
        *,
        name: str = "LAX.AN4.Pro.MALIBU",
        specs: str = "1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        price_usd: str = "49.90",
        cycle: str = "annually",
    ) -> None:
        html = f"""
        <form id="frmConfigureProduct">
          <div class="product-info">
            <p class="product-title">{name}</p>
            <p>{specs}</p>
          </div>
          <select name="billingcycle">
            <option value="{cycle}">${price_usd} USD {cycle.capitalize()}</option>
          </select>
        </form>
        """
        self.pid_pages[pid] = (200, f"Configure {name}", html)

    def set_pid_out_of_stock(self, pid: int) -> None:
        self.pid_pages[pid] = (
            200,
            "Out of Stock",
            _fixture_text("pid_out_of_stock.html"),
        )

    def set_pid_not_found(self, pid: int) -> None:
        self.pid_pages[pid] = (
            200,
            "Shopping Cart",
            _fixture_text("pid_not_found_storefront.html"),
        )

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
        self.fetch_urls.append(url)
        self.active_fetches += 1
        self.max_concurrent_fetches = max(self.max_concurrent_fetches, self.active_fetches)
        try:
            await asyncio.sleep(0.002)
            if self.gated:
                return RawPageSnapshot(
                    requested_url=url,
                    final_url=url,
                    http_status=403,
                    title="Just a moment...",
                    html=_fixture_text("pid_gated_cloudflare.html"),
                    elapsed_ms=15,
                    cf_ray="8f1a2b3c4d5e6f70",
                )

            if "announcementsrss.php" in url:
                return RawPageSnapshot(url, url, 200, "RSS", self.announcements_rss, 12)
            if "/announcements" in url:
                return RawPageSnapshot(url, url, 200, "Announcements", self.announcements_html, 12)
            if "/pages/pricing" in url:
                return RawPageSnapshot(url, url, 200, "Pricing", self.pricing_html, 18)

            m_pid = re.search(r"[?&]pid=(\d+)", url)
            if m_pid:
                pid = int(m_pid.group(1))
                if pid in self.pid_pages:
                    code, title, html = self.pid_pages[pid]
                    final = (
                        f"{self.base_url}/cart.php"
                        if "pid_not_found" in title or "products" in html
                        else url
                    )
                    return RawPageSnapshot(url, final, code, title, html, 22)
                return RawPageSnapshot(
                    url,
                    f"{self.base_url}/cart.php",
                    200,
                    "Shopping Cart",
                    _fixture_text("pid_not_found_storefront.html"),
                    18,
                )

            return RawPageSnapshot(url, url, 200, "OK", "<html></html>", 10)
        finally:
            self.active_fetches -= 1

    async def run_exclusive_checkout(
        self,
        task_fn: Callable[[Any], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        return await task_fn(None)

    async def inspect_account(self) -> dict[str, Any]:
        if self.gated:
            return {
                "health_status": "challenge_gated",
                "logged_in": False,
                "masked_email": "",
                "credit_balance_usd": None,
                "cart_item_count": 0,
                "cf_ray": "8f1a2b3c4d5e6f70",
            }
        if not self.logged_in:
            return {
                "health_status": "login_expired",
                "logged_in": False,
                "masked_email": "",
                "credit_balance_usd": None,
                "cart_item_count": 0,
                "cf_ray": "",
            }
        return {
            "health_status": "healthy",
            "logged_in": True,
            "masked_email": self.masked_email,
            "credit_balance_usd": self.credit_balance_usd,
            "cart_item_count": 0,
            "available_gateways": ["alipay", "wechat", "cryptomus"],
            "cf_ray": "",
        }

    async def open_visible_takeover(
        self,
        target_url: str = "https://www.dmit.io/clientarea.php",
    ) -> str:
        _ = target_url
        return self.takeover_mode


@pytest.fixture
async def m2_env(tmp_path: Path) -> AsyncIterator[dict[str, Any]]:
    data_dir = tmp_path / "data"
    cfg = Settings(
        DATA_DIR=data_dir,
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD="TestAdminPassword!2026",
        API_BEARER_TOKEN="test-api-bearer-token-2026",
        INBOUND_WEBHOOK_TOKEN="test-inbound-trigger-secret",
        DMIT_BASE_URL="http://127.0.0.1:19999",
        BROWSER_AUTO_START=False,
        SNIPE_POLL_SECONDS=20,
        FRONTIER_WINDOW_SIZE=5,
        ENABLE_FRONTIER_EXPLORER=True,
    )
    cfg.ensure_master_key()
    await run_startup_migrations(cfg)

    db = DatabaseManager(cfg)
    secret_mgr = SecretManager.from_settings(cfg)
    event_bus = AsyncEventBus()
    fake_browser = FakeWhmcsBrowserAdapter(cfg.DMIT_BASE_URL)
    dispatched_snipes: list[dict[str, Any]] = []

    async def _record_snipe(**kwargs: Any) -> dict[str, Any]:
        dispatched_snipes.append(kwargs)
        return {"id": len(dispatched_snipes), **kwargs}

    async with db.session() as session:
        await seed_database(session, cfg, secret_mgr)
        await BrowserSessionRepository(session).update_state(health_status="healthy")

    guard = SessionGuard(db, fake_browser, event_bus, cfg)
    scheduler = TieredScheduler(
        db=db,
        browser=fake_browser,
        event_bus=event_bus,
        session_guard=guard,
        settings=cfg,
        snipe_dispatcher=_record_snipe,
        backoff_scale=0.0,
        rng=random.Random(42),
    )

    app = FastAPI()
    install_error_handlers(app)
    app.state.settings = cfg
    app.state.db = db
    app.state.secret_manager = secret_mgr
    app.state.event_bus = event_bus
    app.state.browser = fake_browser
    app.state.session_guard = guard
    app.state.scheduler = scheduler

    app.include_router(auth.router)
    app.include_router(stream.router)
    app.include_router(products.router)
    app.include_router(rules.router)
    app.include_router(browser.router)

    @app.post("/api/v1/_test_trigger_guard")
    async def _test_trigger_dep(_ok: None = Depends(require_trigger_token)) -> dict[str, bool]:
        return {"authorized": True}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield {
            "cfg": cfg,
            "db": db,
            "secret_mgr": secret_mgr,
            "event_bus": event_bus,
            "browser": fake_browser,
            "guard": guard,
            "scheduler": scheduler,
            "dispatched_snipes": dispatched_snipes,
            "app": app,
            "client": client,
        }

    await scheduler.stop()
    await guard.stop()
    await db.dispose()


# ---------------------------------------------------------------------------
# 1. AC-02.1 & AC-02.2: Gate Detection Circuit Breaker & Recovery
# ---------------------------------------------------------------------------


async def test_gate_circuit_breaker_halts_polling_immediately_and_recovers(
    m2_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler: TieredScheduler = m2_env["scheduler"]
    fake_browser: FakeWhmcsBrowserAdapter = m2_env["browser"]
    db: DatabaseManager = m2_env["db"]
    event_bus: AsyncEventBus = m2_env["event_bus"]
    client: httpx.AsyncClient = m2_env["client"]

    # Arm lax_pro_god so PIDs 186 and 183 are in the snipe batch
    async with db.session() as session:
        await ValueSnipeRuleRepository(session).create_rule(
            name="LAX GIA Preset",
            preset_code="lax_pro_god",
            regions=["LAX"],
            tiers=["pro"],
            min_value_score=85,
            max_annual_usd="55.00",
            max_order_usd="55.00",
        )

    sse_events: list[tuple[str, dict[str, Any]]] = []
    event_bus.on("*", lambda evt: sse_events.append((evt.event, evt.data)))

    # AC-02.1: Turn on Cloudflare challenge gate BEFORE running snipe cycle (which has 2 PIDs: 186, 183)
    fake_browser.gated = True
    t0 = time.perf_counter()
    results = await scheduler.run_snipe_cycle()
    trip_elapsed_s = time.perf_counter() - t0

    # Must stop after the VERY FIRST gated response (PID #1 of 2), emitting alert in < 5s
    assert len(results) == 1
    assert results[0]["state"] == "gated"
    assert len(fake_browser.fetch_urls) == 1
    assert trip_elapsed_s < 1.0
    assert scheduler.paused is True

    # Subsequent automatic cycles MUST issue ZERO browser requests while gated!
    await scheduler.run_snipe_cycle()
    await scheduler.run_watchlist_cycle()
    await scheduler.run_frontier_and_announcements_cycle()
    await scheduler.run_catalog_cycle()
    assert len(fake_browser.fetch_urls) == 1

    # 1st strike: silently pauses polling in 'cooldown_retrying' WITHOUT emitting gate_alert notification!
    async with db.session() as session:
        b_state_1 = await BrowserSessionRepository(session).get_state()
        assert b_state_1.health_status == "cooldown_retrying"
        assert b_state_1.last_gate_ray_id == "8f1a2b3c4d5e6f70"
        gate_events_1 = await EventRepository(session).list_events(kind="gate_alert")
        assert len(gate_events_1) == 0

    # 2nd strike (e.g. 10s passive re-verify still hits gate): transitions to 'challenge_gated' and emits alert!
    guard: SessionGuard = m2_env["guard"]
    inspect = AsyncMock(wraps=fake_browser.inspect_account)
    interact = AsyncMock(return_value={"clicked": False})
    monkeypatch.setattr(fake_browser, "inspect_account", inspect)
    monkeypatch.setattr(fake_browser, "run_exclusive_checkout", interact)
    await guard.verify_and_recover(auto_probe=True)
    inspect.assert_awaited_once_with()
    interact.assert_awaited_once()

    async with db.session() as session:
        b_state = await BrowserSessionRepository(session).get_state()
        assert b_state.health_status == "challenge_gated"
        assert b_state.last_gate_ray_id == "8f1a2b3c4d5e6f70"
        gate_events = await EventRepository(session).list_events(kind="gate_alert")
        assert len(gate_events) == 1
        assert len(gate_events[0].deliveries) == 3

    event_names = [e[0] for e in sse_events]
    assert "browser.health_changed" in event_names
    assert "event.created" in event_names

    # AC-02.2: User completes manual verification & login, then triggers POST /api/v1/browser/verify
    fake_browser.gated = False
    fake_browser.logged_in = True
    login_resp = await client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "TestAdminPassword!2026"},
    )
    assert login_resp.status_code == 200

    verify_resp = await client.post("/api/v1/browser/verify")
    assert verify_resp.status_code == 200
    v_body = verify_resp.json()
    assert v_body["health_status"] == "healthy"
    assert v_body["masked_email"] == "al***@example.com"
    assert v_body["credit_balance_usd"] == "68.40"
    assert scheduler.paused is False

    # Polling resumes cleanly after recovery
    fake_browser.set_pid_out_of_stock(186)
    fake_browser.set_pid_out_of_stock(183)
    resumed_results = await scheduler.run_snipe_cycle()
    assert len(resumed_results) == 2


async def test_cooldown_auto_recovery_and_intensive_query_throttle_protection(
    m2_env: dict[str, Any],
) -> None:
    """Verify exponential-backoff passive auto-recovery + intensive burst probe spacing & mid-burst abort."""
    scheduler: TieredScheduler = m2_env["scheduler"]
    guard: SessionGuard = m2_env["guard"]
    fake_browser: FakeWhmcsBrowserAdapter = m2_env["browser"]
    db: DatabaseManager = m2_env["db"]
    client: httpx.AsyncClient = m2_env["client"]
    headers = {"Authorization": "Bearer test-api-bearer-token-2026"}

    # 1. Intensive query throttle: 4 concurrent manual single-PID probes serialize with enforced gap
    for pid in (186, 183, 188, 189):
        fake_browser.set_pid_out_of_stock(pid)

    scheduler.backoff_scale = 0.01  # 4.5~8.5s * 0.01 => ~45~85ms gap per consecutive probe
    fake_browser.fetch_urls.clear()
    fake_browser.max_concurrent_fetches = 0
    scheduler.recorded_throttle_delays.clear()

    t0 = time.perf_counter()
    burst_resps = await asyncio.gather(
        client.post("/api/v1/products/186/probe", headers=headers),
        client.post("/api/v1/products/183/probe", headers=headers),
        client.post("/api/v1/products/188/probe", headers=headers),
        client.post("/api/v1/products/189/probe", headers=headers),
    )
    burst_elapsed = time.perf_counter() - t0
    assert all(r.status_code == 200 for r in burst_resps)
    assert len(fake_browser.fetch_urls) == 4
    assert fake_browser.max_concurrent_fetches == 1
    assert len(scheduler.recorded_throttle_delays) == 3
    assert burst_elapsed >= 0.12

    # 2. Mid-burst gate trip: 1st probe trips gate -> queued burst siblings abort without hitting DMIT!
    fake_browser.fetch_urls.clear()
    fake_browser.gated = True
    gated_burst = await asyncio.gather(
        client.post("/api/v1/products/186/probe", headers=headers),
        client.post("/api/v1/products/183/probe", headers=headers),
        client.post("/api/v1/products/188/probe", headers=headers),
    )
    assert all(r.status_code == 200 for r in gated_burst)
    assert len(fake_browser.fetch_urls) == 1
    assert scheduler.paused is True
    assert guard.is_circuit_open is True

    # 3. Cooldown exponential-backoff passive auto-recovery (0.06s -> 0.12s)
    guard.recovery_schedule_s = (0.06, 0.12)
    guard._recovery_attempt = 0
    guard._schedule_next_recovery(advance_attempt=False)
    await guard.start()

    # Let 1st auto-probe fire while still gated -> stays paused, attempt advances to 1, no duplicate gate_alert spam
    await asyncio.sleep(0.09)
    assert guard.is_circuit_open is True
    assert scheduler.paused is True
    assert guard.recovery_attempt >= 1
    async with db.session() as session:
        gate_alerts = await EventRepository(session).list_events(kind="gate_alert")
        assert len(gate_alerts) == 1

    # Now transient Cloudflare block clears naturally -> 2nd cooldown probe auto-recovers & resumes polling!
    fake_browser.gated = False
    fake_browser.logged_in = True
    deadline = time.monotonic() + 3.0
    while guard.is_circuit_open and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    # Wait for verify_and_recover() to finish committing 'healthy' & recovery event to SQLite
    async with guard._verify_lock:
        pass
    await guard.stop()

    assert guard.is_circuit_open is False
    assert scheduler.paused is False
    assert guard.next_auto_recovery_at is None
    assert guard.recovery_attempt == 0

    async with db.session() as session:
        b_state = await BrowserSessionRepository(session).get_state()
        assert b_state.health_status == "healthy"
        sys_events = await EventRepository(session).list_events(kind="system")
        assert any("自动探活恢复" in e.title for e in sys_events)

    scheduler.backoff_scale = 0.0


async def test_10s_first_passive_cooldown_and_4tier_anti_dilution_scheduler(
    m2_env: dict[str, Any],
) -> None:
    """Verify 10s exact 1st cooldown + 4-tier anti-dilution priority (unallocated frontier & PidWatchRule >> Malibu low-freq > regular)."""
    from backend.services.session_guard import DEFAULT_RECOVERY_SCHEDULE_S

    scheduler: TieredScheduler = m2_env["scheduler"]
    guard: SessionGuard = m2_env["guard"]
    fake_browser: FakeWhmcsBrowserAdapter = m2_env["browser"]
    db: DatabaseManager = m2_env["db"]
    client: httpx.AsyncClient = m2_env["client"]
    headers = {"Authorization": "Bearer test-api-bearer-token-2026"}

    # 1. Verify 1st strike enters silent 10.0s cooldown_retrying with ZERO gate_alert notifications,
    #    and recovers silently with zero alarm events if transient block clears within 10s!
    assert DEFAULT_RECOVERY_SCHEDULE_S[0] == 10.0
    guard.recovery_schedule_s = DEFAULT_RECOVERY_SCHEDULE_S
    t_before = int(time.time())
    dto_s1 = await guard.trip_gate(status="challenge_gated", gate_reason="rate_limit_burst")
    assert dto_s1["health_status"] == "cooldown_retrying"
    assert dto_s1["gate_silent_cooldown"] is True
    assert dto_s1["gate_strike_count"] == 1
    assert guard.next_auto_recovery_at is not None
    assert 9 <= (guard.next_auto_recovery_at - t_before) <= 11
    async with db.session() as session:
        assert await EventRepository(session).list_events(kind="gate_alert") == []
    fake_browser.gated = False
    dto_rec = await guard.verify_and_recover(auto_probe=True)
    assert dto_rec["health_status"] == "healthy"
    assert dto_rec["gate_silent_cooldown"] is False
    assert dto_rec["gate_strike_count"] == 0
    assert guard.is_circuit_open is False

    # 2. Seed regular daily-restock PIDs (is_special=False) and verify 4-tier separation (1800s special, 7200s regular)
    now = int(time.time())
    async with db.session() as session:
        p_repo = ProductRepository(session)
        # Mark all 11 classic special PIDs (including 186 MALIBU) as recently probed 200s ago (< 1800s low-freq threshold!)
        for sp in await p_repo.list_products(is_special=True):
            await p_repo.upsert_product(sp.pid, last_probed_at=now - 200)
        # Add 2 regular daily-restock catalog plans (<218): 101 probed 500s ago (<7200s), 102 probed 8000s ago (>=7200s due!)
        await p_repo.upsert_product(
            101,
            name="LAX.AS3.T1.STARTER",
            is_special=False,
            probe_tier="catalog",
            stock_status="out_of_stock",
            last_probed_at=now - 500,
        )
        await p_repo.upsert_product(
            102,
            name="LAX.AS3.T1.MINI",
            is_special=False,
            probe_tier="catalog",
            stock_status="out_of_stock",
            last_probed_at=now - 8000,
        )

    plan = await scheduler.resolve_polling_plan()
    assert 186 in plan.watchlist_pids
    assert plan.regular_pids == [102, 101]

    # Malibu (probed 200s ago) is NOT due in 1800s low-freq special slice!
    fake_browser.fetch_urls.clear()
    low_due_0 = await scheduler.run_special_low_slice(max_pids=1, now_ts=now)
    assert low_due_0 == []
    assert len(fake_browser.fetch_urls) == 0

    # Once 1800s passes (`now + 1700`), special low slice probes at most `max_pids=1` PID (never flooding all 11!)
    for p in (186, 183, 188):
        fake_browser.set_pid_out_of_stock(p)
    low_due_1 = await scheduler.run_special_low_slice(max_pids=1, now_ts=now + 1700)
    assert len(low_due_1) == 1

    # Regular idle slice only probes PID 102 (probed 8000s ago >= 7200s), skipping 101!
    fake_browser.set_pid_out_of_stock(102)
    reg_due = await scheduler.run_regular_idle_slice(max_pids=1, now_ts=now)
    assert [r["pid"] for r in reg_due] == [102]

    # 3. Setting a restock reminder (`watch_only` PidWatchRule) on MALIBU (186) boosts it to Tier 1 Fast Lane!
    pr = await client.post(
        "/api/v1/pid-rules",
        headers=headers,
        json={"pid": 186, "mode": "watch_only"},
    )
    assert pr.status_code == 200
    plan_boosted = await scheduler.resolve_polling_plan()
    assert plan_boosted.snipe_pids[0] == 186
    assert 186 not in plan_boosted.watchlist_pids

    # 4. Fast-lane unallocated frontier slice (`explore_fast_slice`): 1 rotating across Hot Head [219,220,221] + 1 rotating across [222,223]
    fake_browser.fetch_urls.clear()
    fast1 = await scheduler.frontier_explorer.explore_fast_slice(head_count=1, head_pool_size=3, rolling_count=1)
    fast2 = await scheduler.frontier_explorer.explore_fast_slice(head_count=1, head_pool_size=3, rolling_count=1)
    pids_fast1 = [r["pid"] for r in fast1["results"]]
    pids_fast2 = [r["pid"] for r in fast2["results"]]
    assert pids_fast1 == [219, 222]
    assert pids_fast2 == [220, 223]


# ---------------------------------------------------------------------------
# 2. AC-03.3, AC-04.1, AC-04.2: Critical Polling Bridge & Catalog Isolation
# ---------------------------------------------------------------------------


async def test_value_rule_and_watch_rule_direct_polling_bridge_and_catalog_isolation(
    m2_env: dict[str, Any],
) -> None:
    client: httpx.AsyncClient = m2_env["client"]
    scheduler: TieredScheduler = m2_env["scheduler"]
    fake_browser: FakeWhmcsBrowserAdapter = m2_env["browser"]
    headers = {"Authorization": "Bearer test-api-bearer-token-2026"}

    # Initially no rules armed -> 0 snipe PIDs, 11 seed PIDs in watchlist
    plan0 = await scheduler.resolve_polling_plan()
    assert plan0.snipe_pids == []
    assert len(plan0.watchlist_pids) == 11

    # AC-04.1: Apply 'lax_pro_god' preset -> PIDs 186 and 183 automatically promoted into direct snipe polling!
    vr_resp = await client.post(
        "/api/v1/value-rules",
        headers=headers,
        json={"preset_code": "lax_pro_god", "action": "auto_buy"},
    )
    assert vr_resp.status_code == 200
    plan1 = await scheduler.resolve_polling_plan()
    assert set(plan1.snipe_pids) == {186, 183}

    # AC-04.2: Add unknown PID 299 with mode='watch_only' -> ALSO promoted into high-frequency direct snipe polling!
    pr_resp = await client.post(
        "/api/v1/pid-rules",
        headers=headers,
        json={"pid": 299, "mode": "watch_only"},
    )
    assert pr_resp.status_code == 200
    plan2 = await scheduler.resolve_polling_plan()
    assert 299 in plan2.snipe_pids

    # AC-03.3: Public /pages/pricing sync MUST NEVER overwrite special PID 186's direct probe stock_status
    fake_browser.set_pid_in_stock(186, price_usd="49.90")
    await scheduler.probe_single_pid(186, evaluate_rules=False)

    fake_browser.pricing_html = """
    <div class="pricing-grid">
      <div class="card"><h3>Fake Outdated Malibu</h3><a href="/cart.php?a=add&pid=186">Sold Out</a></div>
      <div class="card"><h3>PVM.LAX.Pro.PalmSpring</h3><a href="/cart.php?a=add&pid=701">Order</a></div>
    </div>
    """
    cat_summary = await scheduler.run_catalog_cycle()
    assert cat_summary["synced_non_special"] == 1

    prods_resp = await client.get("/api/v1/products", headers=headers)
    by_pid = {p["pid"]: p for p in prods_resp.json()["items"]}
    assert by_pid[186]["stock_status"] == "in_stock"
    assert by_pid[186]["is_special"] is True
    assert by_pid[701]["is_special"] is False
    assert by_pid[701]["discovery_source"] == "catalog"


# ---------------------------------------------------------------------------
# 3. AC-05.1, AC-05.2 & AC-08.2: Frontier Discovery, Announcements & Auto-Snipe
# ---------------------------------------------------------------------------


async def test_frontier_precreated_discovery_then_restock_triggers_value_snipe(
    m2_env: dict[str, Any],
) -> None:
    client: httpx.AsyncClient = m2_env["client"]
    scheduler: TieredScheduler = m2_env["scheduler"]
    fake_browser: FakeWhmcsBrowserAdapter = m2_env["browser"]
    dispatched_snipes: list[dict[str, Any]] = m2_env["dispatched_snipes"]
    headers = {"Authorization": "Bearer test-api-bearer-token-2026"}

    # Arm lax_pro_god auto_buy rule
    await client.post(
        "/api/v1/value-rules",
        headers=headers,
        json={"preset_code": "lax_pro_god", "action": "auto_buy"},
    )

    # AC-05.1: max_known_valid_pid starts at 218; PID 221 (max_pid + 3) appears as pre-created out_of_stock
    fake_browser.set_pid_out_of_stock(221)
    explore_res = await scheduler.frontier_explorer.explore_window()
    assert 221 in explore_res["discovered_pids"]

    frontier_dto = (await client.get("/api/v1/frontier", headers=headers)).json()
    assert frontier_dto["max_known_valid_pid"] == 221

    # PID 221 must now be enrolled in the high-frequency snipe polling plan!
    plan = await scheduler.resolve_polling_plan()
    assert 221 in plan.snipe_pids

    # Next snipe poll cycle: PID 221 goes live in_stock as LAX CN2 GIA @ $49.90/yr -> auto-triggers value snipe!
    fake_browser.set_pid_in_stock(
        221,
        name="LAX.AN4.Pro.SURPRISE",
        specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        price_usd="49.90",
    )
    await scheduler.run_snipe_cycle()
    assert any(job["pid"] == 221 and job["trigger_source"] == "value_rule" for job in dispatched_snipes)

    # Manual frontier scan > 50 PIDs must reject with 400
    bad_scan = await client.post(
        "/api/v1/frontier/scan",
        headers=headers,
        json={"start_pid": 220, "end_pid": 280},
    )
    assert bad_scan.status_code == 400
    assert bad_scan.json()["error"]["code"] == "RANGE_TOO_LARGE"


async def test_announcement_rss_deduplicates_and_immediately_probes_new_pid(
    m2_env: dict[str, Any],
) -> None:
    scheduler: TieredScheduler = m2_env["scheduler"]
    fake_browser: FakeWhmcsBrowserAdapter = m2_env["browser"]
    db: DatabaseManager = m2_env["db"]

    fake_browser.announcements_rss = _fixture_text("announcements_rss.xml")
    fake_browser.set_pid_in_stock(
        888,
        name="LAX.AN4.Pro.FLASH888",
        specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        price_usd="39.90",
    )

    ann1 = await scheduler.announcement_extractor.poll_announcements()
    assert ann1["extracted_pids"] == [888, 186, 889]
    assert 888 in ann1["probed_pids"]

    async with db.session() as session:
        p888 = await ProductRepository(session).get_by_pid(888)
        assert p888 is not None
        assert p888.stock_status == "in_stock"
        assert p888.value_score >= 90

    # Second poll with identical RSS XML content hash must skip re-extracting
    url_count_before = len(fake_browser.fetch_urls)
    ann2 = await scheduler.announcement_extractor.poll_announcements()
    assert ann2["extracted_pids"] == []
    # Only fetched the 2 announcement endpoints, zero duplicate PID probes
    assert len(fake_browser.fetch_urls) == url_count_before + 2


# ---------------------------------------------------------------------------
# 4. AC-06.1 & AC-08.1: Jitter Distribution, Sequential Non-Collision & <200ms Simulator
# ---------------------------------------------------------------------------


async def test_jitter_distribution_and_non_colliding_batch_probes(
    m2_env: dict[str, Any],
) -> None:
    scheduler: TieredScheduler = m2_env["scheduler"]
    fake_browser: FakeWhmcsBrowserAdapter = m2_env["browser"]
    client: httpx.AsyncClient = m2_env["client"]
    headers = {"Authorization": "Bearer test-api-bearer-token-2026"}

    # Verify ±20% jitter stays strictly in [0.8x, 1.2x] across 100 samples
    rng = random.Random(2026)
    samples = [compute_jittered_interval(20.0, rng=rng) for _ in range(100)]
    assert all(16.0 <= s <= 24.0 for s in samples)
    assert min(samples) < 18.0 and max(samples) > 22.0

    # Configure 5 snipe-tier special PIDs and run 3 cycles
    for pid in (301, 302, 303, 304, 305):
        fake_browser.set_pid_out_of_stock(pid)
        await client.post(
            "/api/v1/pid-rules",
            headers=headers,
            json={"pid": pid, "mode": "watch_only"},
        )

    fake_browser.fetch_urls.clear()
    fake_browser.max_concurrent_fetches = 0
    for _ in range(3):
        await scheduler.run_snipe_cycle()

    assert len(fake_browser.fetch_urls) == 15
    assert fake_browser.max_concurrent_fetches == 1


async def test_simulate_api_optimistic_locks_sse_rss_and_trigger_auth(
    m2_env: dict[str, Any],
) -> None:
    client: httpx.AsyncClient = m2_env["client"]
    db: DatabaseManager = m2_env["db"]
    secret_mgr: SecretManager = m2_env["secret_mgr"]

    # Unauthenticated calls return structured 401 JSON
    unauth = await client.get("/api/v1/dashboard")
    assert unauth.status_code == 401
    assert unauth.json()["error"]["code"] == "UNAUTHORIZED"

    # Trigger token guard verification
    bad_trig = await client.post(
        "/api/v1/_test_trigger_guard",
        headers={"X-Trigger-Token": "wrong-token"},
    )
    assert bad_trig.status_code == 401
    ok_trig = await client.post(
        "/api/v1/_test_trigger_guard",
        headers={"X-Trigger-Token": "test-inbound-trigger-secret"},
    )
    assert ok_trig.status_code == 200

    # Cookie login flow
    login = await client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "TestAdminPassword!2026"},
    )
    assert login.status_code == 200
    assert "dmit_session" in login.cookies

    me = await client.get("/api/v1/auth/me")
    assert me.status_code == 200
    assert me.json() == {"authenticated": True, "username": "admin"}

    # AC-08.1: POST /api/v1/value-rules/simulate without keywords in < 200ms
    t0 = time.perf_counter()
    sim_resp = await client.post(
        "/api/v1/value-rules/simulate",
        json={
            "scope": "special_and_new",
            "regions": ["LAX"],
            "tiers": ["pro"],
            "min_value_score": 85,
            "max_annual_usd": "55.00",
            "max_order_usd": "55.00",
            "preferred_cycles": ["annually", "biennially"],
        },
    )
    http_ms = (time.perf_counter() - t0) * 1000.0
    assert sim_resp.status_code == 200
    assert http_ms < 200.0
    sim_body = sim_resp.json()
    assert {m["pid"] for m in sim_body["matched"]} == {186, 183}
    assert len(sim_body["rejected_samples"]) == 9
    assert all(len(r["reasons"]) >= 1 for r in sim_body["rejected_samples"])

    # Optimistic locking check on rule PATCH -> 409 on stale version
    created_rule = (
        await client.post("/api/v1/pid-rules", json={"pid": 186, "mode": "watch_only"})
    ).json()
    rule_id = created_rule["id"]
    stale_patch = await client.patch(
        f"/api/v1/pid-rules/{rule_id}",
        json={"mode": "dry_run", "max_order_usd": "55.00", "expected_version": 999},
    )
    assert stale_patch.status_code == 409
    assert stale_patch.json()["error"]["code"] == "VERSION_CONFLICT"

    # RSS 2.0 feed (/feed.xml?token=...)
    async with db.session() as session:
        await EventRepository(session).create_event(
            kind="restock",
            severity="success",
            pid=186,
            title="MALIBU Restocked",
            message="LAX.AN4.Pro.MALIBU is back in stock!",
        )
        feed_token = await SystemSettingsRepository(session, secret_mgr).get_feed_token()

    bad_rss = await client.get("/feed.xml?token=invalid")
    assert bad_rss.status_code == 401

    ok_rss = await client.get(f"/feed.xml?token={feed_token}")
    assert ok_rss.status_code == 200
    rss_root = ET.fromstring(ok_rss.text)
    assert rss_root.tag == "rss"
    titles = [el.text for el in rss_root.findall("./channel/item/title")]
    assert "MALIBU Restocked" in titles

    # SSE Stream initial frame + live published event check
    event_bus: AsyncEventBus = m2_env["event_bus"]

    async def _publish_soon() -> None:
        await asyncio.sleep(0.02)
        await event_bus.publish(
            "probe.completed",
            {"pid": 186, "stock_status": "in_stock", "elapsed_ms": 42},
        )

    pub_task = asyncio.create_task(_publish_soon())
    sse_resp = await client.get("/api/v1/stream?max_events=2")
    await pub_task
    assert sse_resp.status_code == 200
    assert "text/event-stream" in sse_resp.headers["content-type"]
    assert "event: heartbeat" in sse_resp.text
    assert "event: probe.completed" in sse_resp.text
    assert '"pid":186' in sse_resp.text


# ---------------------------------------------------------------------------
# 5. Q-01: Admin-Authenticated HTTP & WebSocket Reverse Proxy for Linux noVNC
# ---------------------------------------------------------------------------


async def test_novnc_http_and_websocket_proxy_enforces_admin_auth(
    m2_env: dict[str, Any],
) -> None:
    app: FastAPI = m2_env["app"]
    cfg: Settings = m2_env["cfg"]
    secret_mgr: SecretManager = m2_env["secret_mgr"]

    # Spin up local 127.0.0.1 HTTP + WebSocket mock noVNC servers on dedicated background threads
    class _MockNoVncHttpHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b"<html><body>Mock noVNC Canvas</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    http_httpd = ThreadingHTTPServer(("127.0.0.1", 0), _MockNoVncHttpHandler)
    http_port = http_httpd.server_address[1]
    http_thread = threading.Thread(target=http_httpd.serve_forever, daemon=True)
    http_thread.start()

    ws_port_box: list[int] = []
    ws_ready = threading.Event()
    ws_stop_loop: list[asyncio.AbstractEventLoop] = []
    ws_stop_evt: list[asyncio.Event] = []

    def _run_ws_server() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _ws_main() -> None:
            stop_ev = asyncio.Event()
            ws_stop_loop.append(loop)
            ws_stop_evt.append(stop_ev)

            async def _ws_echo(ws_conn: Any) -> None:
                async for msg in ws_conn:
                    if isinstance(msg, bytes):
                        await ws_conn.send(b"RFB:" + msg)
                    else:
                        await ws_conn.send("TXT:" + str(msg))

            async with websockets.serve(_ws_echo, "127.0.0.1", 0) as srv:
                ws_port_box.append(srv.sockets[0].getsockname()[1])
                ws_ready.set()
                await stop_ev.wait()

        loop.run_until_complete(_ws_main())
        loop.close()

    ws_thread = threading.Thread(target=_run_ws_server, daemon=True)
    ws_thread.start()
    assert ws_ready.wait(timeout=5.0)
    ws_port = ws_port_box[0]

    try:
        # 1. HTTP noVNC proxy auth check
        cfg.NOVNC_PORT = http_port
        with TestClient(app) as tc:
            unauth_http = tc.get("/api/v1/browser/novnc/vnc.html")
            assert unauth_http.status_code == 401

            session_cookie = secret_mgr.create_session("admin")
            tc.cookies.set("dmit_session", session_cookie)
            auth_http = tc.get("/api/v1/browser/novnc/vnc.html?autoconnect=true")
            assert auth_http.status_code == 200
            assert "Mock noVNC Canvas" in auth_http.text

        # 2. WebSocket noVNC proxy auth check
        cfg.NOVNC_PORT = ws_port
        with TestClient(app) as tc_unauth:
            with pytest.raises(Exception):
                with tc_unauth.websocket_connect("/api/v1/browser/novnc/websockify") as ws:
                    ws.receive_bytes()

        with TestClient(app) as tc_auth:
            tc_auth.cookies.set("dmit_session", secret_mgr.create_session("admin"))
            with tc_auth.websocket_connect("/api/v1/browser/novnc/websockify") as ws:
                ws.send_bytes(b"\x00\x01\x02")
                assert ws.receive_bytes() == b"RFB:\x00\x01\x02"
    finally:
        http_httpd.shutdown()
        http_httpd.server_close()
        if ws_stop_loop and ws_stop_evt:
            ws_stop_loop[0].call_soon_threadsafe(ws_stop_evt[0].set)
        ws_thread.join(timeout=3.0)


# ---------------------------------------------------------------------------
# 6. 1-Click Watch / Unwatch & Real-Time Probe Lane Telemetry Ring Buffer
# ---------------------------------------------------------------------------


async def test_one_click_watch_unwatch_and_realtime_probe_lane_telemetry(
    m2_env: dict[str, Any],
) -> None:
    client: httpx.AsyncClient = m2_env["client"]
    scheduler: TieredScheduler = m2_env["scheduler"]
    fake_browser: FakeWhmcsBrowserAdapter = m2_env["browser"]
    db: DatabaseManager = m2_env["db"]
    event_bus: AsyncEventBus = m2_env["event_bus"]
    headers = {"Authorization": "Bearer test-api-bearer-token-2026"}

    sse_probe_events: list[dict[str, Any]] = []
    sse_stock_events: list[dict[str, Any]] = []
    event_bus.on("probe.completed", lambda evt: sse_probe_events.append(evt.data))
    event_bus.on("product.stock_changed", lambda evt: sse_stock_events.append(evt.data))

    # 1. 1-click watch on classic special PID 186 (empty body {}) -> promotes to 'snipe' + arms watch_only
    w_resp = await client.post("/api/v1/products/186/watch", headers=headers, json={})
    assert w_resp.status_code == 200
    w_body = w_resp.json()
    assert w_body["ok"] is True
    assert w_body["watching"] is True
    assert w_body["product"]["pid"] == 186
    assert w_body["product"]["probe_tier"] == "snipe"
    assert w_body["pid_rule"]["mode"] == "watch_only"
    assert w_body["pid_rule"]["status"] == "armed"
    assert w_body["pid_rule"]["channels"] == ["telegram", "bark", "webhook"]
    assert w_body["product"]["pid_rule"]["mode"] == "watch_only"
    assert any(ev.get("pid") == 186 and ev.get("watching") is True for ev in sse_stock_events)

    plan_after_watch = await scheduler.resolve_polling_plan()
    assert 186 in plan_after_watch.snipe_pids

    # 2. Preserves armed auto_buy / dry_run rule mode & max_order_usd when /watch is clicked again
    await client.post(
        "/api/v1/pid-rules",
        headers=headers,
        json={"pid": 186, "mode": "auto_buy", "max_order_usd": "55.00"},
    )
    w_preserve = (
        await client.post("/api/v1/products/186/watch", headers=headers)
    ).json()
    assert w_preserve["pid_rule"]["mode"] == "auto_buy"
    assert w_preserve["pid_rule"]["max_order_usd"] == "55.00"
    assert w_preserve["pid_rule"]["status"] == "armed"

    # 3. 1-click watch on brand-new unknown PID 399 with probe_now=True
    fake_browser.set_pid_out_of_stock(399)
    w_new = (
        await client.post(
            "/api/v1/products/399/watch",
            headers=headers,
            json={"channels": ["telegram"], "probe_now": True},
        )
    ).json()
    assert w_new["ok"] is True
    assert w_new["product"]["pid"] == 399
    assert w_new["product"]["is_special"] is True
    assert w_new["product"]["probe_tier"] == "snipe"
    assert w_new["product"]["stock_status"] == "out_of_stock"
    assert w_new["pid_rule"]["channels"] == ["telegram"]

    # 4. Regular catalog plan (is_special=False): watch promotes to 'snipe', unwatch demotes back to 'catalog'
    async with db.session() as session:
        await ProductRepository(session).upsert_product(
            105,
            name="LAX.AS3.T1.TINY",
            is_special=False,
            probe_tier="catalog",
            stock_status="out_of_stock",
        )
    w_reg = (await client.post("/api/v1/products/105/watch", headers=headers, json={})).json()
    assert w_reg["product"]["probe_tier"] == "snipe"
    assert 105 in (await scheduler.resolve_polling_plan()).snipe_pids

    uw_reg = (await client.delete("/api/v1/products/105/watch", headers=headers)).json()
    assert uw_reg["ok"] is True
    assert uw_reg["watching"] is False
    assert uw_reg["product"]["probe_tier"] == "catalog"
    assert uw_reg["product"]["pid_rule"] is None
    assert 105 not in (await scheduler.resolve_polling_plan()).snipe_pids

    # 5. Frontier-promoted 'snipe' PID WITHOUT a PidWatchRule row can also be cancelled in 1 click!
    fake_browser.set_pid_out_of_stock(220)
    await scheduler.frontier_explorer.scan_range(219, 220)
    assert 220 in (await scheduler.resolve_polling_plan()).snipe_pids
    uw_front = (await client.delete("/api/v1/products/220/watch", headers=headers)).json()
    assert uw_front["ok"] is True
    assert uw_front["watching"] is False
    assert uw_front["product"]["probe_tier"] == "watchlist"
    assert 220 not in (await scheduler.resolve_polling_plan()).snipe_pids

    # 6. Trigger probes across lanes (fast_rule, special_low, regular_low, announcement, manual)
    fake_browser.set_pid_out_of_stock(186)
    await scheduler.run_snipe_cycle(max_pids=1)

    now = int(time.time())
    async with db.session() as session:
        p_repo = ProductRepository(session)
        await p_repo.upsert_product(183, last_probed_at=now - 5000)
        await p_repo.upsert_product(105, last_probed_at=now - 9000)
    fake_browser.set_pid_out_of_stock(183)
    fake_browser.set_pid_out_of_stock(105)
    await scheduler.run_special_low_slice(max_pids=1, now_ts=now)
    await scheduler.run_regular_idle_slice(max_pids=1, now_ts=now)

    fake_browser.announcements_rss = (
        "<rss><channel><item><description>"
        "https://www.dmit.io/cart.php?a=add&amp;pid=777"
        "</description></item></channel></rss>"
    )
    fake_browser.set_pid_in_stock(777, name="LAX.AN4.Pro.PROMO777", price_usd="39.90")
    await scheduler.announcement_extractor.poll_announcements()

    # Verify SSE probe.completed telemetry payload fields and lane labels
    assert len(sse_probe_events) >= 6
    by_lane = {ev["lane"]: ev for ev in sse_probe_events}
    assert by_lane["manual"]["lane_label"] == "手动即时探测"
    assert by_lane["fast_frontier"]["lane_label"] == "前哨空号嗅探"
    assert by_lane["fast_rule"]["lane_label"] == "重点高频监控"
    assert by_lane["special_low"]["lane_label"] == "特殊款低频巡航"
    assert by_lane["regular_low"]["lane_label"] == "日常款闲时巡航"
    assert by_lane["announcement"]["lane_label"] == "官方公告提取"

    empty_frontier_logs = [
        ev for ev in sse_probe_events if ev["pid"] == 219 and ev["stock_status"] == "not_found"
    ]
    assert len(empty_frontier_logs) == 1
    assert empty_frontier_logs[0]["name"] == "未分配前哨连号 #219"

    # Verify GET /api/v1/probes/recent returns newest-first ring buffer with monotonic seq
    recent_resp = await client.get("/api/v1/probes/recent?limit=20", headers=headers)
    assert recent_resp.status_code == 200
    recent_body = recent_resp.json()
    assert recent_body["total"] == len(recent_body["items"])
    assert recent_body["total"] >= 6
    seqs = [item["seq"] for item in recent_body["items"]]
    assert seqs == sorted(seqs, reverse=True)
    assert recent_body["items"][0]["pid"] == 777
    assert recent_body["items"][0]["lane"] == "announcement"

    # 7. Simulate post-restart empty ring buffer -> GET /api/v1/probes/recent hydrates from DB + empty frontier map!
    scheduler.recent_probes.clear()
    scheduler._probe_seq = 0
    hydrated_resp = await client.get("/api/v1/probes/recent?limit=50", headers=headers)
    assert hydrated_resp.status_code == 200
    hydrated_items = hydrated_resp.json()["items"]
    hydrated_by_pid = {item["pid"]: item for item in hydrated_items}
    assert 777 in hydrated_by_pid
    assert 219 in hydrated_by_pid
    assert hydrated_by_pid[219]["name"] == "未分配前哨连号 #219"
    assert hydrated_by_pid[219]["lane"] == "fast_frontier"

    # Unwatch 186 and confirm cleanup
    uw_186 = (await client.delete("/api/v1/products/186/watch", headers=headers)).json()
    assert uw_186["ok"] is True
    assert uw_186["watching"] is False
    assert uw_186["product"]["probe_tier"] == "watchlist"
    assert uw_186["product"]["pid_rule"] is None
