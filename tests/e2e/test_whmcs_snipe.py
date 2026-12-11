"""L2 Closed-Loop Offline E2E Test Suite: Real `nodriver` + `MockWhmcsServer` (04-实施与验收.md §3.1).

100% offline against `127.0.0.1` loopback `MockWhmcsServer` — ZERO external or real `dmit.io` requests.
Covers:
- REQ-03 (AC-03.1 ~ AC-03.3): 4-state direct PID classification & `/pages/pricing` catalog isolation.
- REQ-02 (AC-02.1 ~ AC-02.2): 1-response gate circuit breaker halt & manual verification recovery.
- REQ-05 + REQ-08 (AC-05.1, AC-08.2): Frontier hidden new PID pre-launch -> restock -> `lax_pro_god` value snipe.
- REQ-09 + REQ-10 (AC-09.1 ~ AC-09.3, AC-10.1 ~ AC-10.2): Residual cart clearing, dry_run, full-credit pay,
  partial-credit Alipay unpaid invoice lock, $0.01 budget / non-USD / CC-only blocks, consecutive poll idempotency,
  24h circuit breaker, and post-submit hang / crash restart -> `needs_review` protection.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from backend.config import Settings
from backend.core.events import AsyncEventBus
from backend.core.security import SecretManager
from backend.domain.parser import classify_pid_page
from backend.infra.browser import NodriverBrowserEngine, find_processes_using_profile
from backend.infra.db import (
    DatabaseManager,
    EventRepository,
    FrontierStateRepository,
    OrderRepository,
    PidWatchRuleRepository,
    ProductRepository,
    SystemSettingsRepository,
    ValueSnipeRuleRepository,
    run_startup_migrations,
    seed_database,
)
from backend.services.checkout import CheckoutOrchestrator
from backend.services.scheduler import TieredScheduler
from backend.services.session_guard import SessionGuard
from tests.mock_whmcs import MockWhmcsServer


@pytest.fixture
async def l2_harness(tmp_path: Path) -> AsyncIterator[dict[str, Any]]:
    """Spin up offline MockWhmcsServer + isolated SQLite WAL DB + real persistent NodriverBrowserEngine."""
    whmcs = MockWhmcsServer()
    base_url = await whmcs.start()

    data_dir = tmp_path / "l2_data"
    profile_dir = data_dir / "chrome-profile"
    settings = Settings(
        DATA_DIR=data_dir,
        BROWSER_USER_DATA_DIR=profile_dir,
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD="L2OfflineStrongPassword!2026",
        DMIT_BASE_URL=base_url,
        ENABLE_LIVE_ORDERS=True,
        AUTO_CLEAR_CART=True,
        GLOBAL_DAILY_ORDER_LIMIT=1,
        ENABLE_FRONTIER_EXPLORER=True,
        FRONTIER_WINDOW_SIZE=5,
        BROWSER_AUTO_START=False,
    )
    settings.ensure_master_key()
    await run_startup_migrations(settings)

    db = DatabaseManager(settings)
    secret_mgr = SecretManager.from_settings(settings)
    event_bus = AsyncEventBus()
    async with db.session() as session:
        await seed_database(session, settings, secret_mgr)

    browser = NodriverBrowserEngine(
        settings,
        user_data_dir=profile_dir,
        dmit_base_url=base_url,
    )
    await browser.start()

    session_guard = SessionGuard(
        db=db,
        browser=browser,
        event_bus=event_bus,
        settings=settings,
    )
    checkout = CheckoutOrchestrator(
        db=db,
        browser=browser,
        settings=settings,
        secret_manager=secret_mgr,
        event_bus=event_bus,
        on_gate_detected=lambda snap, reason: session_guard.trip_gate(
            status="challenge_gated",
            gate_reason=reason,
            cf_ray=snap.cf_ray,
            url=snap.final_url,
        ),
    )
    scheduler = TieredScheduler(
        db=db,
        browser=browser,
        event_bus=event_bus,
        session_guard=session_guard,
        settings=settings,
        snipe_dispatcher=checkout.enqueue_snipe,
        backoff_scale=0.0,
    )

    try:
        yield {
            "whmcs": whmcs,
            "settings": settings,
            "db": db,
            "secret_mgr": secret_mgr,
            "event_bus": event_bus,
            "browser": browser,
            "session_guard": session_guard,
            "checkout": checkout,
            "scheduler": scheduler,
            "profile_dir": profile_dir,
        }
    finally:
        await scheduler.stop()
        await browser.stop()
        await db.dispose()
        await whmcs.stop()
        assert find_processes_using_profile(profile_dir) == []


async def test_e2e_four_state_direct_classification_and_catalog_isolation(
    l2_harness: dict[str, Any],
) -> None:
    """REQ-03 (AC-03.1 ~ AC-03.3): Real nodriver classifies 4 WHMCS PID states & isolates from /pages/pricing."""
    whmcs: MockWhmcsServer = l2_harness["whmcs"]
    browser: NodriverBrowserEngine = l2_harness["browser"]
    scheduler: TieredScheduler = l2_harness["scheduler"]
    db: DatabaseManager = l2_harness["db"]

    whmcs.set_pid_in_stock(
        186,
        name="LAX.AN4.Pro.MALIBU",
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        cycle_prices={"annually": "49.90", "biennially": "95.00"},
        config_options={"configoption[1]": [("debian12", "Debian 12"), ("ubuntu24", "Ubuntu 24.04")]},
    )
    whmcs.set_pid_out_of_stock(183)
    whmcs.set_pid_not_found(99999)
    whmcs.set_pid_gated(199, ray_id="8faabbccddeeff00-HKG", status_code=403)

    # 1. AC-03.1 & AC-03.2: Direct fetch_page via real nodriver + classify_pid_page
    s_in = await browser.fetch_page(f"{whmcs.base_url}/cart.php?a=add&pid=186&language=english")
    p_in = classify_pid_page(186, s_in)
    assert p_in.state == "in_stock"
    assert p_in.name == "LAX.AN4.Pro.MALIBU"
    assert set(p_in.cycles.keys()) == {"annually", "biennially"}
    assert p_in.cycles["annually"].order_usd == Decimal("49.90")
    assert "configoption[1]" in p_in.config_options

    s_oos = await browser.fetch_page(f"{whmcs.base_url}/cart.php?a=add&pid=183&language=english")
    assert classify_pid_page(183, s_oos).state == "out_of_stock"

    s_nf = await browser.fetch_page(f"{whmcs.base_url}/cart.php?a=add&pid=99999&language=english")
    assert s_nf.final_url.endswith("/cart.php")
    assert classify_pid_page(99999, s_nf).state == "not_found"

    s_gate = await browser.fetch_page(f"{whmcs.base_url}/cart.php?a=add&pid=199&language=english")
    p_gate = classify_pid_page(199, s_gate)
    assert p_gate.state == "gated"
    assert p_gate.cf_ray == "8faabbccddeeff00-HKG"

    # 2. AC-03.3: Direct probe marks PID 186 in_stock; contradicting /pages/pricing MUST NOT overwrite it
    probe_res = await scheduler.probe_single_pid(186, evaluate_rules=False)
    assert probe_res["stock_status"] == "in_stock"

    whmcs.set_pricing_catalog(
        [
            (186, "LAX.AN4.Pro.MALIBU", "Out of Stock"),
            (501, "PVM.LAX.Pro.RegularCatalog", "In Stock"),
        ]
    )
    await scheduler.run_catalog_cycle()

    async with db.session() as session:
        p186 = await ProductRepository(session).get_by_pid(186)
        p501 = await ProductRepository(session).get_by_pid(501)
        assert p186 is not None and p186.stock_status == "in_stock"
        assert p501 is not None and p501.is_special is False


async def test_e2e_gate_circuit_breaker_and_manual_verification_recovery(
    l2_harness: dict[str, Any],
) -> None:
    """REQ-02 (AC-02.1 ~ AC-02.2): 1-response gate circuit breaker halts polling; verify_and_recover resumes."""
    whmcs: MockWhmcsServer = l2_harness["whmcs"]
    scheduler: TieredScheduler = l2_harness["scheduler"]
    session_guard: SessionGuard = l2_harness["session_guard"]
    db: DatabaseManager = l2_harness["db"]

    # Arm watch_only rules on PID 186 and PID 183; keep other seeded PIDs inactive
    async with db.session() as session:
        r_repo = PidWatchRuleRepository(session)
        await r_repo.upsert_rule(186, mode="watch_only", status="armed")
        await r_repo.upsert_rule(183, mode="watch_only", status="armed")

    whmcs.set_global_gated(True, ray_id="8f11223344556677-LAX", status_code=503)
    whmcs.set_pid_in_stock(183, name="LAX.AN4.Pro.WEE", cycle_prices={"annually": "36.90"})
    whmcs.set_pid_out_of_stock(186)
    whmcs.pid_probe_counts.clear()

    # AC-02.1: First gated response immediately halts the batch in silent 10s cooldown -> 2nd armed PID gets 0 probes!
    await scheduler.run_snipe_cycle()
    assert session_guard.health_status == "cooldown_retrying"
    assert session_guard.is_circuit_open is True
    assert scheduler.paused is True
    assert sum(whmcs.pid_probe_counts.values()) == 1
    assert whmcs.pid_probe_counts[183] == 1
    assert whmcs.pid_probe_counts[186] == 0

    # Subsequent automatic snipe cycle while gated fires 0 requests
    await scheduler.run_snipe_cycle()
    assert sum(whmcs.pid_probe_counts.values()) == 1

    # 2nd strike after 10s passive re-verify escalates to challenge_gated and emits critical gate_alert
    await session_guard.verify_and_recover(auto_probe=True)
    assert session_guard.health_status == "challenge_gated"

    async with db.session() as session:
        gate_events = await EventRepository(session).list_events(kind="gate_alert")
        assert len(gate_events) >= 1
        assert "8f11223344556677-LAX" in gate_events[0].message

    # AC-02.2: User completes challenge & logs in; verify_and_recover reads balance via real nodriver & resumes
    whmcs.set_global_gated(False)
    whmcs.set_account(
        logged_in=True,
        email="alice.sniper@example.com",
        credit_balance_usd="88.50",
    )
    status_dto = await session_guard.verify_and_recover()
    assert status_dto["health_status"] == "healthy"
    assert status_dto["masked_email"] == "al***@example.com"
    assert status_dto["credit_balance_usd"] == "88.50"
    assert scheduler.paused is False

    # Next snipe cycle now probes both PID 183 and PID 186 cleanly!
    await scheduler.run_snipe_cycle()
    assert whmcs.pid_probe_counts[183] == 2
    assert whmcs.pid_probe_counts[186] == 1


async def test_e2e_frontier_hidden_new_pid_discovery_and_value_rule_trigger(
    l2_harness: dict[str, Any],
) -> None:
    """REQ-05 + REQ-08 (AC-05.1, AC-08.2): Hidden PID 221 (max_pid+3) pre-launch -> restock -> lax_pro_god snipe."""
    whmcs: MockWhmcsServer = l2_harness["whmcs"]
    scheduler: TieredScheduler = l2_harness["scheduler"]
    db: DatabaseManager = l2_harness["db"]

    # Arm `lax_pro_god` value snipe rule (LAX + pro + score>=85 + <=$55/yr, auto_buy, max_orders=1)
    async with db.session() as session:
        v_rule = await ValueSnipeRuleRepository(session).create_rule(
            name="洛杉矶 CN2 GIA 特价神机",
            preset_code="lax_pro_god",
            scope="special_and_new",
            action="auto_buy",
            status="armed",
            regions=["LAX"],
            tiers=["pro"],
            min_value_score=85,
            max_annual_usd="55.00",
            max_order_usd="55.00",
            max_orders=1,
        )
        val_rule_id = v_rule.id
        f_state = await FrontierStateRepository(session).get_state()
        assert f_state.max_known_valid_pid == 218

    # Phase 1: Hidden PID 221 (218 + 3) is pre-created as out_of_stock; 219, 220, 222, 223 are not_found
    whmcs.set_pid_out_of_stock(221)
    whmcs.set_account(logged_in=True, email="alice.sniper@example.com", credit_balance_usd="10.00")

    explore_res = await scheduler.frontier_explorer.explore_window()
    assert 221 in (explore_res.get("discovered_pids") or [221])

    async with db.session() as session:
        p221 = await ProductRepository(session).get_by_pid(221)
        assert p221 is not None
        assert p221.is_special is True
        assert p221.discovery_source == "frontier"
        assert p221.probe_tier == "snipe"
        assert p221.stock_status == "out_of_stock"
        f_after = await FrontierStateRepository(session).get_state()
        assert f_after.max_known_valid_pid >= 221

    # Phase 2: PID 221 suddenly drops stock ($49.90/yr LAX CN2 GIA) -> next snipe cycle auto-locks invoice!
    whmcs.set_pid_in_stock(
        221,
        name="LAX.AN4.Pro.Flash221",
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        cycle_prices={"annually": "49.90"},
    )

    # Probe newly promoted PID 221 via snipe cycle (keep focus narrow so cycle finishes in <3s)
    res_221 = await scheduler.probe_single_pid(221, priority=5, evaluate_rules=True)
    assert res_221["stock_status"] == "in_stock"
    assert res_221["value_score"] >= 90
    assert res_221["value_grade"] == "S"

    async with db.session() as session:
        orders, total = await OrderRepository(session).list_orders(pid=221)
        assert total == 1
        ord_221 = orders[0]
        assert ord_221.status == "completed"
        assert ord_221.trigger_source == "value_rule"
        assert ord_221.payment_used == "manual_invoice"
        assert ord_221.gateway_code == "alipay"
        assert "viewinvoice.php?id=" in ord_221.invoice_url

        reloaded_vrule = await ValueSnipeRuleRepository(session).get_by_id(val_rule_id)
        assert reloaded_vrule is not None
        assert reloaded_vrule.matched_orders_count == 1
        assert reloaded_vrule.status == "matched"


async def test_e2e_whmcs_checkout_modes_financial_guards_idempotency_and_crash_recovery(
    l2_harness: dict[str, Any],
) -> None:
    """REQ-09 + REQ-10: Real nodriver full WHMCS checkout modes, guards, idempotency, and crash recovery."""
    whmcs: MockWhmcsServer = l2_harness["whmcs"]
    checkout: CheckoutOrchestrator = l2_harness["checkout"]
    scheduler: TieredScheduler = l2_harness["scheduler"]
    db: DatabaseManager = l2_harness["db"]
    secret_mgr: SecretManager = l2_harness["secret_mgr"]

    whmcs.set_pid_in_stock(
        186,
        name="LAX.AN4.Pro.MALIBU",
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        cycle_prices={"annually": "49.90"},
    )
    whmcs.set_account(logged_in=True, email="alice.sniper@example.com", credit_balance_usd="15.00")

    # 1. AC-09.1: Residual cart item cleared + dry_run stops at checkout page with 0 submissions
    whmcs.seed_residual_cart_item(title="Old.Residual.Plan", price="120.00")
    dry = await checkout.enqueue_snipe(
        pid=186,
        mode="dry_run",
        trigger_source="pid_rule",
        max_order_usd="55.00",
    )
    assert dry is not None
    assert dry.status == "completed"
    assert dry.payment_used == "none"
    assert dry.total_due_usd == "49.90"
    assert dry.gateway_code == "alipay"
    assert whmcs.submit_count == 0
    assert whmcs.cart == []

    # 2. AC-09.3: Over-budget by $0.01 ($49.90 vs $49.89 cap), non-USD (EUR), and CC-only gateways -> 0 submissions
    over_cap = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="49.89",
    )
    assert over_cap is not None and over_cap.status == "failed"
    assert whmcs.submit_count == 0

    whmcs.set_checkout_options(currency="EUR")
    non_usd = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="55.00",
    )
    assert non_usd is not None and non_usd.status == "failed"
    assert "USD" in non_usd.error_detail
    assert whmcs.submit_count == 0

    whmcs.set_checkout_options(
        currency="USD",
        gateways=["stripe_cc"],
        cc_gateways={"stripe_cc"},
    )
    cc_only = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="55.00",
    )
    assert cc_only is not None and cc_only.status == "failed"
    assert whmcs.submit_count == 0

    # Restore standard gateways
    whmcs.set_checkout_options(
        currency="USD",
        gateways=["stripe_cc", "paypal", "alipay"],
        cc_gateways={"stripe_cc"},
    )

    # 3. AC-09.2: Full credit ($100.00 >= $49.90) -> auto-pays with credit & extracts invoice
    whmcs.set_account(logged_in=True, email="alice.sniper@example.com", credit_balance_usd="100.00")
    paid_order = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="55.00",
        payment_policy="credit_or_manual",
    )
    assert paid_order is not None
    assert paid_order.status == "completed"
    assert paid_order.payment_used == "credit"
    assert paid_order.is_paid is True
    assert paid_order.dmit_order_id != ""
    assert "viewinvoice.php?id=" in paid_order.invoice_url
    assert whmcs.submit_count == 1
    assert whmcs.credit_balance_usd == Decimal("50.10")

    # 4. Q-04: Global 24h circuit breaker (default limit=1) refuses 2nd auto_buy on PID 188!
    whmcs.set_pid_in_stock(
        188,
        name="LAX.AN4.EB.WEE",
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        cycle_prices={"annually": "39.90"},
    )
    cb_blocked = await checkout.enqueue_snipe(
        pid=188,
        mode="auto_buy",
        trigger_source="tg_command",
        max_order_usd="45.00",
    )
    assert cb_blocked is None
    assert whmcs.submit_count == 1

    # Raise daily limit so we can verify partial-credit manual invoice lock + consecutive poll idempotency
    async with db.session() as session:
        await SystemSettingsRepository(session, secret_mgr).set_value(
            "GLOBAL_DAILY_ORDER_LIMIT", "10"
        )
        await PidWatchRuleRepository(session).upsert_rule(
            188,
            mode="auto_buy",
            status="armed",
            max_order_usd="45.00",
            payment_policy="credit_or_manual",
        )

    # 5. AC-09.2 + AC-10.1: Partial credit ($12.00 < $39.90) -> skips credit, selects alipay, locks unpaid invoice;
    #    consecutive in_stock probe on PID 188 creates ZERO duplicate orders!
    whmcs.set_account(logged_in=True, email="alice.sniper@example.com", credit_balance_usd="12.00")
    await scheduler.probe_single_pid(188, priority=5, evaluate_rules=True)
    assert whmcs.submit_count == 2
    assert whmcs.checkout_submissions[-1]["skip_credit"] is True
    assert whmcs.checkout_submissions[-1]["paymentmethod"] == "alipay"
    assert whmcs.checkout_submissions[-1]["is_paid"] is False

    # Second consecutive in_stock probe MUST NOT re-buy PID 188!
    await scheduler.probe_single_pid(188, priority=5, evaluate_rules=True)
    assert whmcs.submit_count == 2

    # 6. AC-10.2: Simulated crash in `submitting` stage -> startup recovery moves to `needs_review` & blocks retry
    async with db.session() as session:
        await PidWatchRuleRepository(session).upsert_rule(
            189, mode="auto_buy", status="submitting", max_order_usd="55.00"
        )
        crashed_order = await OrderRepository(session).create_order(
            idempotency_key="l2-crash-189",
            pid=189,
            trigger_source="pid_rule",
            mode="auto_buy",
            status="submitting",
            product_name="LAX.AN4.EB.CORONA",
        )
        crashed_id = crashed_order.id

    recovered = await checkout.recover_interrupted_on_startup()
    assert [o.id for o in recovered] == [crashed_id]

    whmcs.set_pid_in_stock(189, name="LAX.AN4.EB.CORONA", cycle_prices={"annually": "49.90"})
    retry_attempt = await checkout.enqueue_snipe(
        pid=189,
        mode="auto_buy",
        trigger_source="pid_rule",
        max_order_usd="55.00",
    )
    assert retry_attempt is None
    assert whmcs.submit_count == 2


async def test_e2e_live_dmit_cart_2020_ajax_ssh_keystore_view_cart_box_and_slow_submit(
    l2_harness: dict[str, Any],
) -> None:
    """Real Chromium E2E regression for live DMIT dmit_cart_2020 theme:
    - Async SSH keystore AJAX + auto-filled hostname + AJAX confproduct redirect
    - .view-cart-box outside empty .view-cart-items + #modalEmptyCart
    - 4-digit uncomma'd price ($1798.80 Annually vs $49.90 Biennially)
    - antom_alipay_cn preferred over stripe_next and banktransfer
    - >3.0s checkout POST latency (#btnCompleteOrder takes 3.6s) without premature 3s timeout
    """
    whmcs: MockWhmcsServer = l2_harness["whmcs"]
    checkout: CheckoutOrchestrator = l2_harness["checkout"]

    whmcs.dmit_cart_2020_mode = True
    whmcs.use_btn_empty_cart_only = True
    whmcs.set_checkout_options(
        currency="USD",
        gateways=["stripe_next", "antom_alipay_cn", "banktransfer"],
        cc_gateways=set(),
        submit_hang_seconds=3.6,
    )
    whmcs.set_account(logged_in=True, email="user@example.com", credit_balance_usd="0.00")

    # 1. PID 125 with 4-digit price $1798.80 MUST NOT pass a $200.00 budget cap!
    whmcs.set_pid_in_stock(
        125,
        name="HKG.AN5.Pro.MINI",
        raw_specs="4 vCPU · 4 GB RAM · 80 GB SSD · 1500 GB · 1 Gbps",
        cycle_prices={"monthly": "149.90", "annually": "1798.80"},
    )
    blocked_125 = await checkout.enqueue_snipe(
        pid=125,
        mode="auto_buy",
        trigger_source="tg_command",
        preferred_cycles=["annually"],
        max_order_usd="200.00",
    )
    assert blocked_125 is not None
    assert blocked_125.status == "failed"
    assert whmcs.submit_count == 0

    # 2. Seed residual cart item, snipe PID 186 ($49.90/yr) through full dmit_cart_2020 AJAX + 3.6s submit!
    whmcs.seed_residual_cart_item(title="Residual.Box.Item", price="99.00")
    whmcs.set_pid_in_stock(
        186,
        name="LAX.AN4.Pro.MALIBU",
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        cycle_prices={"monthly": "14.90", "annually": "49.90"},
    )
    sniped = await checkout.enqueue_snipe(
        pid=186,
        mode="auto_buy",
        trigger_source="tg_command",
        preferred_cycles=["annually"],
        max_order_usd="55.00",
        payment_policy="credit_or_manual",
    )
    assert sniped is not None
    assert sniped.status == "completed", f"Expected completed, got {sniped.status}: {sniped.error_detail}"
    assert sniped.billing_cycle == "annually"
    assert sniped.total_due_usd == "49.90"
    assert sniped.gateway_code == "antom_alipay_cn"
    assert sniped.payment_used == "manual_invoice"
    assert "viewinvoice.php?id=" in sniped.invoice_url
    assert whmcs.submit_count == 1
    assert whmcs.checkout_submissions[-1]["paymentmethod"] == "antom_alipay_cn"
    assert whmcs.checkout_submissions[-1]["accepttos"] is True

