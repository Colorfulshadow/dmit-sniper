"""L1 Pure Domain Core Unit Tests covering M2 parser, valuation, and dual-track rule matcher.

Verifies AC-03.1, AC-03.2, AC-04.1, AC-05.2, AC-07.1, AC-07.2, AC-08.1, AC-08.2, and WHMCS checkout DOM contracts.
"""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest

from backend.domain import (
    BASE_MARKET_ANNUAL_USD,
    PREFERRED_GATEWAY_ORDER,
    SEED_SPECIAL_PLANS,
    VALUE_RULE_PRESETS,
    CycleQuote,
    HardwareSpecs,
    RawPageSnapshot,
    annualize_decimal,
    classify_pid_page,
    detect_line_tier,
    detect_region,
    evaluate_value_rule,
    extract_cycle_quotes,
    extract_latest_unpaid_invoice_id,
    extract_pids_from_announcement,
    extract_product_title,
    extract_visible_validation_error,
    match_gateway_preference,
    match_pid_rule,
    parse_cart_view,
    parse_checkout_page,
    parse_clientarea_account,
    parse_hardware,
    parse_order_confirmation,
    product_is_candidate_for_value_rule,
    score_product,
    simulate_value_rule,
)

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"
DOMAIN_DIR = Path(__file__).resolve().parents[2] / "backend" / "domain"


def _load_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Pure Domain Architecture & Core Type Compatibility Guards
# ---------------------------------------------------------------------------


def test_domain_package_has_zero_io_db_or_browser_imports() -> None:
    forbidden_roots = {
        "nodriver",
        "zendriver",
        "playwright",
        "selenium",
        "httpx",
        "requests",
        "aiohttp",
        "sqlalchemy",
        "aiosqlite",
        "sqlite3",
        "alembic",
        "fastapi",
        "uvicorn",
    }
    py_files = list(DOMAIN_DIR.glob("*.py"))
    assert len(py_files) >= 5

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in forbidden_roots, f"Forbidden import '{alias.name}' in {py_file.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                assert root not in forbidden_roots, f"Forbidden import '{node.module}' in {py_file.name}"
                assert not node.module.startswith("urllib.request"), f"Network import in {py_file.name}"


def test_core_types_interoperability_when_present() -> None:
    try:
        from backend.core.types import RawPageSnapshot as CoreRawPageSnapshot
    except ImportError:
        pytest.skip("backend.core.types not created yet")

    html = _load_fixture("pid_in_stock_malibu.html")
    core_snap = CoreRawPageSnapshot(
        requested_url="https://www.dmit.io/cart.php?a=add&pid=186&language=english",
        final_url="https://www.dmit.io/cart.php?a=confproduct&i=0",
        http_status=200,
        title="Shopping Cart - DMIT Inc.",
        html=html,
        elapsed_ms=210,
    )
    info = classify_pid_page(186, core_snap)  # type: ignore[arg-type]
    assert info.state == "in_stock"
    assert info.name == "LAX.AN4.Pro.MALIBU"


# ---------------------------------------------------------------------------
# 2. PID 4-State Classifier & Unified Product Title Selector (AC-03.1, AC-03.2)
# ---------------------------------------------------------------------------


def test_classify_pid_in_stock_malibu_extracts_full_metadata() -> None:
    html = _load_fixture("pid_in_stock_malibu.html")
    assert extract_product_title(html) == "LAX.AN4.Pro.MALIBU"

    snap = RawPageSnapshot(
        requested_url="https://www.dmit.io/cart.php?a=add&pid=186&language=english",
        final_url="https://www.dmit.io/cart.php?a=confproduct&i=0",
        http_status=200,
        title="Shopping Cart - DMIT Inc.",
        html=html,
        elapsed_ms=185,
    )
    info = classify_pid_page(186, snap)
    assert info.pid == 186
    assert info.state == "in_stock"
    assert info.name == "LAX.AN4.Pro.MALIBU"
    assert "1 vCPU" in info.raw_specs
    assert "1000 GB" in info.raw_specs
    assert "CN2 GIA" in info.raw_specs
    assert set(info.cycles.keys()) == {"annually"}
    assert info.cycles["annually"].order_usd == Decimal("49.90")
    assert info.cycles["annually"].annual_usd == Decimal("49.90")
    assert info.config_options["configoption[101]"] == [
        ("901", "Debian 12 x86_64"),
        ("902", "Ubuntu 24.04 LTS"),
    ]
    assert "customfield[15]" in info.config_options


def test_unified_title_fallback_and_per_month_traps() -> None:
    html = _load_fixture("pid_in_stock_heading_fallback_and_traps.html")
    # Falls back to #frmConfigureProduct h2 while skipping generic h3 headings
    assert extract_product_title(html) == "LAX.AN4.Pro.Special"

    snap = RawPageSnapshot(
        requested_url="https://www.dmit.io/cart.php?a=add&pid=301&language=english",
        final_url="https://www.dmit.io/cart.php?a=confproduct&i=0",
        http_status=200,
        title="Configure - DMIT Inc.",
        html=html,
        elapsed_ms=150,
    )
    info = classify_pid_page(301, snap)
    assert info.state == "in_stock"
    assert info.name == "LAX.AN4.Pro.Special"
    # 'monthly' ("Starting from $4.00"), 'semiannually' ("per month"), 'triennially' ("/mo") MUST be rejected!
    assert set(info.cycles.keys()) == {"annually", "biennially"}
    assert info.cycles["annually"].order_usd == Decimal("88.00")
    assert info.cycles["annually"].annual_usd == Decimal("88.00")
    assert info.cycles["biennially"].order_usd == Decimal("99.80")
    assert info.cycles["biennially"].annual_usd == Decimal("49.90")
    assert info.config_options["customfield[22]"][0][0] == "agree"


def test_classify_pid_radio_and_hidden_single_price_fallbacks() -> None:
    radio_html = """
    <form id="frmConfigureProduct">
      <h1>HKG.AN4.Pro.Flash</h1>
      <div class="package-desc">1C/1G/20G/500G/500Mbps</div>
      <label><input type="radio" name="billingcycle" value="annually" checked> $119.00 USD Annually</label>
      <label><input type="radio" name="billingcycle" value="biennially"> $218.00 USD Biennially</label>
    </form>
    """
    snap_radio = RawPageSnapshot("u", "u", 200, "Configure", radio_html, 100)
    info_radio = classify_pid_page(401, snap_radio)
    assert info_radio.state == "in_stock"
    assert info_radio.name == "HKG.AN4.Pro.Flash"
    assert info_radio.cycles["annually"].annual_usd == Decimal("119.00")
    assert info_radio.cycles["biennially"].annual_usd == Decimal("109.00")

    hidden_html = """
    <form id="frmConfigureProduct">
      <h3>TYO.AN4.EB.Fixed</h3>
      <div class="product-desc">1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps</div>
      <input type="hidden" name="billingcycle" value="annually">
      <div class="product-pricing">$79.90 USD Annually</div>
    </form>
    """
    snap_hidden = RawPageSnapshot("u", "u", 200, "Configure", hidden_html, 95)
    info_hidden = classify_pid_page(402, snap_hidden)
    assert info_hidden.state == "in_stock"
    assert info_hidden.name == "TYO.AN4.EB.Fixed"
    assert info_hidden.cycles["annually"].order_usd == Decimal("79.90")


def test_classify_pid_out_of_stock_not_found_and_gated() -> None:
    # Out of stock
    oos_html = _load_fixture("pid_out_of_stock.html")
    oos_snap = RawPageSnapshot(
        requested_url="https://www.dmit.io/cart.php?a=add&pid=186&language=english",
        final_url="https://www.dmit.io/cart.php?a=add&pid=186&language=english",
        http_status=200,
        title="Shopping Cart - Out of Stock",
        html=oos_html,
        elapsed_ms=120,
    )
    oos_info = classify_pid_page(186, oos_snap)
    assert oos_info.state == "out_of_stock"
    assert oos_info.name is None

    # Alert-danger out-of-stock variant
    alert_snap = RawPageSnapshot(
        "u",
        "u",
        200,
        "Cart",
        '<div class="alert alert-danger">This bundle is currently unavailable.</div>',
        80,
    )
    assert classify_pid_page(187, alert_snap).state == "out_of_stock"

    # Not found (redirected back to /cart.php storefront containing unrelated product cards)
    nf_html = _load_fixture("pid_not_found_storefront.html")
    nf_snap = RawPageSnapshot(
        requested_url="https://www.dmit.io/cart.php?a=add&pid=99999&language=english",
        final_url="https://www.dmit.io/cart.php",
        http_status=200,
        title="Shopping Cart - Cloud Instances",
        html=nf_html,
        elapsed_ms=130,
    )
    nf_info = classify_pid_page(99999, nf_snap)
    assert nf_info.state == "not_found"

    # Gated (Cloudflare Turnstile 403 + Ray ID extraction)
    gated_html = _load_fixture("pid_gated_cloudflare.html")
    gated_snap = RawPageSnapshot(
        requested_url="https://www.dmit.io/cart.php?a=add&pid=186&language=english",
        final_url="https://www.dmit.io/cart.php?a=add&pid=186&language=english",
        http_status=403,
        title="Just a moment...",
        html=gated_html,
        elapsed_ms=45,
    )
    gated_info = classify_pid_page(186, gated_snap)
    assert gated_info.state == "gated"
    assert gated_info.gate_reason != ""
    assert gated_info.cf_ray == "8f1a2b3c4d5e6f70"

    # Gated even on HTTP 200 if Attention Required / Turnstile DOM is returned
    gated_200 = RawPageSnapshot(
        "u",
        "u",
        200,
        "Attention Required! | Cloudflare",
        '<div class="cf-wrapper" data-ray="9988776655aabbcc">Security check</div>',
        50,
    )
    gated_200_info = classify_pid_page(186, gated_200)
    assert gated_200_info.state == "gated"
    assert gated_200_info.cf_ray == "9988776655aabbcc"


# ---------------------------------------------------------------------------
# 3. Announcements & Promo Page PID Discovery (AC-05.2)
# ---------------------------------------------------------------------------


def test_extract_pids_from_announcements_rss_and_promo_html() -> None:
    rss_xml = _load_fixture("announcements_rss.xml")
    assert extract_pids_from_announcement(rss_xml) == [888, 186, 889]

    promo_html = _load_fixture("announcements_page.html")
    pids = extract_pids_from_announcement(promo_html)
    assert 890 in pids and 891 in pids
    assert len(pids) == 2


# ---------------------------------------------------------------------------
# 4. WHMCS Cart, Checkout, Order Confirmation & Account Parsers (REQ-09)
# ---------------------------------------------------------------------------


def test_parse_cart_view_populated_empty_and_non_usd() -> None:
    cart = parse_cart_view(_load_fixture("cart_view_populated.html"))
    assert cart.is_empty is False
    assert cart.item_count == 1
    assert cart.total_quantity == 1
    assert cart.items[0].title == "LAX.AN4.Pro.MALIBU"
    assert cart.items[0].quantity == 1
    assert cart.recurring_by_cycle == {"annually": Decimal("49.90")}
    assert cart.recurring_usd == Decimal("49.90")
    assert cart.total_due_today_usd == Decimal("49.90")
    assert cart.is_usd is True
    assert cart.currency_code == "USD"
    assert cart.has_checkout_button is True
    assert cart.has_empty_cart_button is True
    assert cart.remove_urls == ["cart.php?a=remove&r=p&i=0"]

    empty_cart = parse_cart_view(_load_fixture("cart_view_empty.html"))
    assert empty_cart.is_empty is True
    assert empty_cart.items == []

    eur_cart = parse_cart_view(
        '<div class="view-cart-items"><div class="item"><span class="item-title">Test</span>'
        '<input name="qty[0]" value="1"></div></div><span id="totalDueToday">€49.90 EUR</span>'
    )
    assert eur_cart.is_usd is False
    assert eur_cart.currency_code == "EUR"


def test_parse_checkout_page_full_credit_partial_credit_and_cc_only() -> None:
    assert PREFERRED_GATEWAY_ORDER == (
        "alipay",
        "alipay_global",
        "wechat",
        "wxpay",
        "stripe",
        "paypal",
        "cryptomus",
        "usdt",
        "banktransfer",
    )

    full = parse_checkout_page(_load_fixture("checkout_full_credit.html"))
    assert full.is_logged_in is True
    assert full.has_checkout_form is True
    assert "stripe_cc" in full.credit_card_gateways
    assert full.non_cc_gateways == ["paypal", "alipay", "cryptomus"]
    assert full.recommended_gateway == "alipay"
    assert full.has_full_credit is True
    assert full.has_partial_credit is False
    assert full.has_use_credit_option is True
    assert full.has_skip_credit_option is True
    assert full.credit_available_usd == Decimal("120.00")
    assert full.total_due_usd == Decimal("49.90")
    assert full.is_usd is True
    assert full.has_accept_tos is True
    assert full.has_submit_button is True

    partial = parse_checkout_page(_load_fixture("checkout_partial_credit.html"))
    assert partial.is_logged_in is True
    assert partial.has_full_credit is False
    assert partial.has_partial_credit is True
    assert partial.credit_available_usd == Decimal("12.50")
    assert partial.recommended_gateway == "wechat"

    cc_only = parse_checkout_page(_load_fixture("checkout_cc_only.html"))
    assert cc_only.non_cc_gateways == []
    assert cc_only.recommended_gateway is None


def test_parse_order_confirmation_and_clientarea_account() -> None:
    unpaid = parse_order_confirmation(
        _load_fixture("order_confirmation_unpaid.html"),
        final_url="https://www.dmit.io/cart.php?a=complete",
    )
    assert unpaid.dmit_order_id == "2026120988"
    assert unpaid.dmit_invoice_id == "776655"
    assert unpaid.invoice_url == "https://www.dmit.io/viewinvoice.php?id=776655"
    assert unpaid.is_paid is False

    paid = parse_order_confirmation(
        _load_fixture("invoice_paid.html"),
        final_url="http://127.0.0.1:18090/viewinvoice.php?id=776656",
    )
    assert paid.dmit_invoice_id == "776656"
    assert paid.invoice_url == "http://127.0.0.1:18090/viewinvoice.php?id=776656"
    assert paid.is_paid is True

    acct = parse_clientarea_account(_load_fixture("clientarea_account.html"))
    assert acct.is_logged_in is True
    assert acct.masked_email == "al***@example.com"
    assert acct.credit_balance_usd == Decimal("68.40")
    assert acct.cart_item_count == 2
    assert acct.is_gated is False

    logged_out = parse_clientarea_account('<form action="/dologin.php"><input name="username"></form>')
    assert logged_out.is_logged_in is False
    assert logged_out.masked_email is None


# ---------------------------------------------------------------------------
# 5. Hardware, Region/Tier, Annualization & Valuation Scoring (AC-07.1, AC-07.2)
# ---------------------------------------------------------------------------


def test_seeds_presets_and_market_baselines_complete() -> None:
    seed_pids = [p["pid"] for p in SEED_SPECIAL_PLANS]
    assert seed_pids == [186, 183, 188, 189, 152, 182, 199, 204, 212, 215, 218]
    assert set(VALUE_RULE_PRESETS.keys()) == {
        "lax_pro_god",
        "lax_eb_value",
        "apac_pro_flash",
        "any_s_god",
    }
    assert BASE_MARKET_ANNUAL_USD[("LAX", "pro")] == 155.0
    assert BASE_MARKET_ANNUAL_USD["HKG"]["pro"] == 340.0


def test_detect_region_line_tier_and_parse_hardware_formats() -> None:
    assert detect_region("LAX.AN4.Pro.MALIBU") == "LAX"
    assert detect_region("HKG.AN4.Pro.TINY") == "HKG"
    assert detect_region("TYO.AN4.EB.WEE") == "TYO"
    assert detect_region("SJC.T1.WEE") == "SJC"
    assert detect_region("Unknown.Mystery.Box", "Datacenter: Los Angeles") == "LAX"
    assert detect_region("EUR.FRA.Standard") == "OTHER"

    assert detect_line_tier("LAX.AN4.Pro.MALIBU") == "pro"
    assert detect_line_tier("LAX.sPro.Creator") == "pro"
    assert detect_line_tier("Promo Product Special", "CMIN2 Eyeball Network") == "eb"
    assert detect_line_tier("LAX.AN4.EB.CORONA") == "eb"
    assert detect_line_tier("SJC.T1.WEE") == "t1"
    assert detect_line_tier("Custom Mystery", "Standard BGP") == "other"

    assert parse_hardware("1C/1G/20G/1000G") == HardwareSpecs(1.0, 1.0, 20.0, 1000.0, 0.0)
    assert parse_hardware("1C2G") == HardwareSpecs(1.0, 2.0, 0.0, 0.0, 0.0)
    assert parse_hardware("1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps") == HardwareSpecs(
        1.0, 1.0, 20.0, 1000.0, 1.0
    )
    assert parse_hardware("1 vCPU · 512 MB RAM · 10 GB NVMe · 4 TB · 500 Mbps") == HardwareSpecs(
        1.0, 0.5, 10.0, 4000.0, 0.5
    )


def test_annualize_decimal_multipliers_and_ambiguity_rejection() -> None:
    assert annualize_decimal("10.00", "monthly") == Decimal("120.00")
    assert annualize_decimal("28.88", "quarterly") == Decimal("115.52")
    assert annualize_decimal("30.00", "semiannually") == Decimal("60.00")
    assert annualize_decimal("49.90", "annually") == Decimal("49.90")
    assert annualize_decimal("99.80", "biennially") == Decimal("49.90")
    assert annualize_decimal("99.90", "triennially") == Decimal("33.30")

    # AC-07.2: Reject non-monthly strings containing "per month", "/mo", or "Starting from"
    assert annualize_decimal("4.00", "annually", "Annually - $4.00 USD per month") is None
    assert annualize_decimal("3.50", "biennially", "$3.50/mo billed biennially") is None
    assert annualize_decimal("4.00", "monthly", "Starting from $4.00 USD") is None

    quotes = extract_cycle_quotes(
        [
            ("annually", "$4.00 USD per month"),
            ("semiannually", "Starting from $25.00 USD"),
            ("biennially", "$99.80 USD Biennially"),
        ]
    )
    assert list(quotes.keys()) == ["biennially"]
    assert quotes["biennially"].annual_usd == Decimal("49.90")


def test_score_product_malibu_god_machine_vs_palmspring_retail() -> None:
    # AC-07.1: LAX.AN4.Pro.MALIBU (1C/1G/20G/1000G @ $49.90/yr) MUST score >= 90 Grade S, pro
    malibu_val = score_product(
        name="LAX.AN4.Pro.MALIBU",
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        annual_usd=Decimal("49.90"),
    )
    assert malibu_val.region_code == "LAX"
    assert malibu_val.line_tier == "pro"
    assert malibu_val.value_score >= 90
    assert malibu_val.value_grade == "S"

    # Supports tuple unpacking (score, grade) as well
    score_num, grade_str = malibu_val
    assert score_num >= 90 and grade_str == "S"

    # AC-07.1: PVM.LAX.Pro.PalmSpring @ $288.00/yr MUST score < 75
    palmspring_val = score_product(
        name="PVM.LAX.Pro.PalmSpring",
        raw_specs="2 vCPU · 2 GB RAM · 40 GB SSD · 2000 GB · 2 Gbps",
        annual_usd=Decimal("288.00"),
    )
    assert palmspring_val.value_score < 75
    assert palmspring_val.value_grade in ("B", "C")

    palmspring_bare = score_product("PVM.LAX.Pro.PalmSpring", "", Decimal("288.00"))
    assert palmspring_bare.value_score < 75

    # Tier-1 cap: t1 with ratio < 3.0 MUST cap at <= 86 (never S)
    t1_mid = score_product(
        name="SJC.T1.Mini",
        raw_specs="1C/1G/20G/800G/1Gbps",
        annual_usd=Decimal("22.00"),  # ref=55.0 -> ratio=2.5 (<3.0)
    )
    assert t1_mid.line_tier == "t1"
    assert t1_mid.value_score <= 86
    assert t1_mid.value_grade != "S"


# ---------------------------------------------------------------------------
# 6. Single-PID & Multi-Dimensional Value Rule Matchers (AC-08.1, AC-08.2)
# ---------------------------------------------------------------------------


def test_match_pid_rule_preferred_cycle_budget_and_watch_only() -> None:
    product = {
        "pid": 186,
        "name": "LAX.AN4.Pro.MALIBU",
        "stock_status": "in_stock",
        "cycles": {
            "annually": CycleQuote("annually", "$88.00 USD Annually", Decimal("88.00"), Decimal("88.00")),
            "biennially": CycleQuote(
                "biennially", "$99.80 USD Biennially", Decimal("99.80"), Decimal("49.90")
            ),
        },
    }

    # auto_buy skips annually ($88 > $55) if cap is $55 -> rejects both since $99.80 > $55 order cap
    over_cap = match_pid_rule(
        {
            "pid": 186,
            "mode": "auto_buy",
            "preferred_cycles": ["annually", "biennially"],
            "max_order_usd": "55.00",
        },
        product,
    )
    assert not over_cap
    assert over_cap.matched is False
    assert "单笔实付超限" in over_cap.reason

    # auto_buy with $100 order cap picks first preferred cycle <= $100 ('annually'), or if preferred=['biennially','annually'] picks 'biennially'
    pick_bi = match_pid_rule(
        {
            "pid": 186,
            "mode": "auto_buy",
            "preferred_cycles": ["biennially", "annually"],
            "max_order_usd": "100.00",
        },
        product,
    )
    assert pick_bi.matched is True
    assert pick_bi.selected_cycle == "biennially"
    assert pick_bi.order_usd == Decimal("99.80")

    # watch_only without max_order_usd automatically picks best annualized cycle ('biennially' @ $49.90/yr)
    watch_match = match_pid_rule({"pid": 186, "mode": "watch_only"}, product)
    assert watch_match.matched is True
    assert watch_match.selected_cycle == "biennially"
    assert watch_match.annual_usd == Decimal("49.90")


def test_evaluate_value_rule_biennial_fallback_and_chinese_rejection_reasons() -> None:
    # AC-07.2: Annually ($88.00) exceeds max_annual_usd ($55.00), but Biennially ($99.80 -> $49.90/yr) qualifies!
    biennial_deal = {
        "pid": 305,
        "name": "LAX.AN4.Pro.NEWFLASH",
        "is_special": True,
        "discovery_source": "frontier",
        "stock_status": "in_stock",
        "raw_specs": "1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        "cycles": {
            "annually": CycleQuote("annually", "$88.00 USD Annually", Decimal("88.00"), Decimal("88.00")),
            "biennially": CycleQuote(
                "biennially", "$99.80 USD Biennially", Decimal("99.80"), Decimal("49.90")
            ),
        },
    }
    criteria = {
        "scope": "new_only",
        "regions": ["LAX"],
        "tiers": ["pro"],
        "min_cpu": 1,
        "min_ram_gb": 1,
        "min_disk_gb": 20,
        "min_traffic_gb": 500,
        "min_value_score": 85,
        "preferred_cycles": ["annually", "biennially"],
        "max_annual_usd": "55.00",
        "max_order_usd": "100.00",
    }
    match = evaluate_value_rule(criteria, biennial_deal, require_in_stock=True)
    assert match.matched is True
    assert match.selected_cycle == "biennially"
    assert match.annual_usd == Decimal("49.90")
    assert match.order_usd == Decimal("99.80")
    assert match.value_score >= 90
    assert match.reasons == []

    # Multi-criterion failure must produce explicit Chinese reasons for EVERY failed check
    bad_plan = {
        "pid": 501,
        "name": "PVM.HKG.T1.Regular",
        "is_special": False,
        "discovery_source": "catalog",
        "stock_status": "in_stock",
        "raw_specs": "1 vCPU · 0.5 GB RAM · 10 GB SSD · 200 GB · 100 Mbps",
        "cycles": {
            "annually": CycleQuote("annually", "$199.00 USD Annually", Decimal("199.00"), Decimal("199.00")),
        },
    }
    strict_criteria = {
        "scope": "special_and_new",
        "regions": ["LAX"],
        "tiers": ["pro"],
        "include_keyword": "MALIBU",
        "exclude_keyword": "Regular",
        "min_cpu": 2,
        "min_ram_gb": 2,
        "min_disk_gb": 20,
        "min_traffic_gb": 1000,
        "min_value_score": 85,
        "max_annual_usd": "55.00",
        "max_order_usd": "55.00",
    }
    rejected = evaluate_value_rule(strict_criteria, bad_plan)
    assert rejected.matched is False
    joined = " | ".join(rejected.reasons)
    assert "监控范围" in joined
    assert "地区不匹配" in joined
    assert "线路不匹配" in joined
    assert "未包含指定关键词" in joined
    assert "命中排除关键词" in joined
    assert "CPU 核数不足" in joined
    assert "内存不足" in joined
    assert "硬盘不足" in joined
    assert "月流量不足" in joined
    assert "折算年付超限" in joined
    assert "单笔实付超限" in joined
    assert "性价比评分不足" in joined


def test_simulate_value_rule_under_50ms_and_candidate_polling_bridge() -> None:
    # AC-08.1: No keyword required — LAX + CN2 GIA (pro) + annual <= $55 + score >= 85 in < 50ms
    catalog = list(SEED_SPECIAL_PLANS) + [
        {
            "pid": 600 + i,
            "name": f"PVM.LAX.Pro.Standard-{i}",
            "is_special": False,
            "discovery_source": "catalog",
            "stock_status": "in_stock",
            "raw_specs": "2 vCPU · 2 GB RAM · 40 GB SSD · 2000 GB · 2 Gbps",
            "min_annual_usd": "288.00",
            "best_cycle": "annually",
        }
        for i in range(60)
    ]

    report = simulate_value_rule(VALUE_RULE_PRESETS["lax_pro_god"], catalog)
    assert report.elapsed_ms < 50.0
    matched_pids = {m.pid for m in report.matched}
    assert matched_pids == {186, 183}
    assert len(report.rejected_samples) > 0
    assert all(len(sample.reasons) > 0 for sample in report.rejected_samples)

    # AC-04.1: Unpriced newly added special PID is also treated as polling candidate for lax_pro_god
    unpriced_special = {
        "pid": 299,
        "name": "DMIT PID 299",
        "is_special": True,
        "discovery_source": "manual",
        "stock_status": "out_of_stock",
        "raw_specs": "",
        "cycles": {},
    }
    assert product_is_candidate_for_value_rule(VALUE_RULE_PRESETS["lax_pro_god"], unpriced_special) is True
    assert product_is_candidate_for_value_rule(VALUE_RULE_PRESETS["lax_pro_god"], SEED_SPECIAL_PLANS[0]) is True
    # Known HKG seed plan is NOT polled for a LAX-only rule
    hkg_seed = next(p for p in SEED_SPECIAL_PLANS if p["pid"] == 199)
    assert product_is_candidate_for_value_rule(VALUE_RULE_PRESETS["lax_pro_god"], hkg_seed) is False


def test_all_four_presets_and_gateway_priority_chain() -> None:
    # Verify all 4 built-in presets run cleanly in < 50ms
    extra_apac_flash = [
        *SEED_SPECIAL_PLANS,
        {
            "pid": 888,
            "name": "HKG.AN4.Pro.Flash",
            "is_special": True,
            "discovery_source": "announcement",
            "stock_status": "in_stock",
            "raw_specs": "1 vCPU · 1 GB RAM · 20 GB SSD · 500 GB · 500 Mbps",
            "cycles": {
                "annually": CycleQuote("annually", "$119.90 USD Annually", Decimal("119.90"), Decimal("119.90"))
            },
        },
    ]
    for preset_code, preset in VALUE_RULE_PRESETS.items():
        rep = simulate_value_rule(preset, extra_apac_flash)
        assert rep.elapsed_ms < 50.0, f"Preset {preset_code} took {rep.elapsed_ms}ms"
        assert len(rep.matched) >= 1, f"Preset {preset_code} matched zero items"

    # Exhaustive gateway auto-selection order check
    for idx in range(len(PREFERRED_GATEWAY_ORDER)):
        available = list(reversed(PREFERRED_GATEWAY_ORDER[idx:]))
        radios = "".join(
            f'<input type="radio" name="paymentmethod" value="{gw}">' for gw in available
        )
        snap = parse_checkout_page(
            f'<a href="/logout.php">Logout</a><form id="frmCheckout">{radios}'
            '<span id="totalCartPrice">$36.90 USD</span></form>'
        )
        assert snap.recommended_gateway == PREFERRED_GATEWAY_ORDER[idx]


def test_probed_pid_info_and_orm_models_direct_matching() -> None:
    # 1. Direct ProbedPidInfo -> match_pid_rule & evaluate_value_rule
    html = _load_fixture("pid_in_stock_malibu.html")
    probed = classify_pid_page(
        186,
        RawPageSnapshot("u", "u", 200, "Cart", html, 110),
    )
    pid_res = match_pid_rule({"pid": 186, "mode": "dry_run", "max_order_usd": "50.00"}, probed)
    assert pid_res.matched is True
    assert pid_res.selected_cycle == "annually"
    assert pid_res.order_usd == Decimal("49.90")

    val_res = evaluate_value_rule(VALUE_RULE_PRESETS["any_s_god"], probed, require_in_stock=True)
    assert val_res.matched is True
    assert val_res.value_grade == "S"

    # 2. Direct ORM model compatibility (ProductModel, PidWatchRuleModel, ValueSnipeRuleModel)
    try:
        from backend.infra.db.models import PidWatchRuleModel, ProductModel, ValueSnipeRuleModel
    except ImportError:
        pytest.skip("ORM models not available yet")

    orm_product = ProductModel(
        pid=186,
        name="LAX.AN4.Pro.MALIBU",
        is_special=True,
        probe_tier="snipe",
        stock_status="in_stock",
        region_code="LAX",
        line_tier="pro",
        cpu_cores=1.0,
        ram_gb=1.0,
        disk_gb=20.0,
        traffic_gb=1000.0,
        port_gbps=1.0,
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        cycles_json='{"annually":{"cycle":"annually","raw_label":"$49.90 USD (annually)","order_usd":"49.90","annual_usd":"49.90"}}',
        options_json="{}",
        min_annual_usd=49.90,
        best_cycle="annually",
        value_score=94,
        value_grade="S",
        discovery_source="seed",
        first_seen_at=1700000100,
    )
    orm_pid_rule = PidWatchRuleModel(
        pid=186,
        mode="auto_buy",
        status="armed",
        preferred_cycles_json='["annually","biennially"]',
        max_order_usd="55.00",
        expected_name="MALIBU",
        payment_policy="credit_or_manual",
    )
    orm_val_rule = ValueSnipeRuleModel(
        name="LAX GIA Preset",
        preset_code="lax_pro_god",
        scope="new_only",
        action="auto_buy",
        status="armed",
        regions_json='["LAX"]',
        tiers_json='["pro"]',
        min_value_score=85,
        max_annual_usd="55.00",
        max_order_usd="55.00",
        preferred_cycles_json='["annually","biennially"]',
        armed_since_seq=1700000000,  # first_seen_at (1700000100) > armed_since_seq -> qualifies as new!
    )

    assert match_pid_rule(orm_pid_rule, orm_product).matched is True
    assert evaluate_value_rule(orm_val_rule, orm_product, require_in_stock=True).matched is True


def test_real_dmit_http200_pages_with_passive_cf_jsd_turnstile_and_hidden_modal_not_false_gated() -> None:
    """Regression: HTTP 200 live DMIT pages embed /cdn-cgi/challenge-platform/scripts/... & Turnstile JS & hidden password modal."""
    passive_cf_footer = """
      <form id="frmGeneratePassword" action="#">
        <div class="alert alert-danger hidden">Please enter a number between 8 and 64 for the password length</div>
      </form>
      <script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>
      <script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>
      <script src="https://www.dmit.io/cdn-cgi/challenge-platform/scripts/precursor/main.js?ray=a673766ab83d01f1"></script>
    """

    # 1. Logged-in HTTP 200 clientarea.php with CF-Ray header + passive challenge-platform & Turnstile scripts
    clientarea_html = f"""<!doctype html>
    <html><head><title>Client Area - DMIT, Inc.</title></head>
    <body>
      <a href="/index.php?rp=/logout">Logout</a>
      <input type="text" name="firstname" value="Alice" />
      <input type="email" name="email" value="alice.live@example.com" />
      <div class="stat-credit">Available Credit Balance: $42.80 USD</div>
      <div class="cf-turnstile" data-sitekey="0x4AAA"></div>
      {passive_cf_footer}
    </body></html>"""
    acct = parse_clientarea_account(clientarea_html)
    assert acct.is_gated is False
    assert acct.is_logged_in is True
    assert acct.masked_email == "al***@example.com"
    assert acct.credit_balance_usd == Decimal("42.80")

    clientarea_snap = RawPageSnapshot(
        requested_url="https://www.dmit.io/clientarea.php?action=details&language=english",
        final_url="https://www.dmit.io/clientarea.php?action=details&language=english",
        http_status=200,
        title="Client Area - DMIT, Inc.",
        html=clientarea_html,
        elapsed_ms=420,
        cf_ray="a67371884ae71dd7-CDG",
    )
    assert classify_pid_page(0, clientarea_snap).state != "gated"

    # 2. Out-of-stock HTTP 200 PID 186 page with passive CF scripts + CF-Ray header -> MUST be out_of_stock, NOT gated!
    oos_live_html = f"""<!doctype html>
    <html><head><title>Shopping Cart - DMIT, Inc.</title></head>
    <body>
      <div id="order-standard_cart"><h1>Out of Stock</h1><p>We are currently out of stock on this item.</p></div>
      {passive_cf_footer}
    </body></html>"""
    oos_snap = RawPageSnapshot(
        requested_url="https://www.dmit.io/cart.php?a=add&pid=186&language=english",
        final_url="https://www.dmit.io/cart.php?a=add&pid=186&language=english",
        http_status=200,
        title="Shopping Cart - DMIT, Inc.",
        html=oos_live_html,
        elapsed_ms=390,
        cf_ray="a6737683c96501f1-CDG",
    )
    assert classify_pid_page(186, oos_snap).state == "out_of_stock"

    # 3. Not-found HTTP 200 PID 99999 redirected to /cart.php containing hidden .alert-danger inside #frmGeneratePassword -> MUST be not_found!
    nf_live_html = f"""<!doctype html>
    <html><head><title>Shopping Cart - DMIT, Inc.</title></head>
    <body>
      <div id="order-standard_cart"><div class="products"><div class="card">Regular Plan</div></div></div>
      {passive_cf_footer}
    </body></html>"""
    nf_snap = RawPageSnapshot(
        requested_url="https://www.dmit.io/cart.php?a=add&pid=99999&language=english",
        final_url="https://www.dmit.io/cart.php",
        http_status=200,
        title="Shopping Cart - DMIT, Inc.",
        html=nf_live_html,
        elapsed_ms=350,
        cf_ray="a67376947e2901f1-CDG",
    )
    assert classify_pid_page(99999, nf_snap).state == "not_found"

    # 4. In-stock live PID with .product-title outside #frmConfigureProduct + passive CF scripts
    instock_outer_title_html = f"""<!doctype html>
    <html><head><title>Shopping Cart - DMIT, Inc.</title></head>
    <body>
      <div id="order-standard_cart">
        <div class="product-info">
          <span class="product-title">PVM.LAX.Pro.PalmSpring</span>
          <p>2 vCPU · 2 GB RAM · 40 GB SSD · 2000 GB · 2 Gbps</p>
        </div>
        <form id="frmConfigureProduct" method="post">
          <select name="billingcycle"><option value="annually">$288.00 USD Annually</option></select>
        </form>
      </div>
      {passive_cf_footer}
    </body></html>"""
    in_snap = RawPageSnapshot(
        requested_url="https://www.dmit.io/cart.php?a=add&pid=265&language=english",
        final_url="https://www.dmit.io/cart.php?a=confproduct&i=0",
        http_status=200,
        title="Shopping Cart - DMIT, Inc.",
        html=instock_outer_title_html,
        elapsed_ms=410,
        cf_ray="a67376947e2901f1-CDG",
    )
    in_info = classify_pid_page(265, in_snap)
    assert in_info.state == "in_stock"
    assert in_info.name == "PVM.LAX.Pro.PalmSpring"
    assert extract_product_title(instock_outer_title_html) == "PVM.LAX.Pro.PalmSpring"

    # 5. Real 403/503 Cloudflare Turnstile interstitial STILL returns gated!
    real_403 = RawPageSnapshot(
        "https://www.dmit.io/cart.php?a=add&pid=186",
        "https://www.dmit.io/cart.php?a=add&pid=186",
        403,
        "Just a moment...",
        _load_fixture("pid_gated_cloudflare.html"),
        30,
        "8f1a2b3c4d5e6f70",
    )
    assert classify_pid_page(186, real_403).state == "gated"


def test_live_dmit_custom_orderform_specs_and_unallocated_pid281_not_found() -> None:
    """Verify real DMIT `.cart-products-title` + `.products-desc-item` + `.cart-products-box[pid]` DOM."""
    # 1. Live DMIT in-stock configuration page structure (.cart-products-title + .products-desc-item + .highspeed-quota)
    live_instock_html = """<!doctype html>
    <html><head><title>Shopping Cart - DMIT, Inc.</title></head>
    <body>
      <form id="frmConfigureProduct" method="post">
        <select id="inputBillingcycle" name="billingcycle">
          <option value="monthly">$126.90 USD Monthly</option>
          <option value="annually">$1522.80 USD Annually</option>
        </select>
        <div class="cart-products-top">
          <div class="cart-products-title">HKG.AS3.Pro.MINI</div>
        </div>
        <div class="cart-products-desc">
          <div class="products-desc-item">
            <div class="desc-item-text">
              <div class="desc-item-title">vCPU</div>
              <div class="desc-item-value">2 vCores</div>
            </div>
          </div>
          <div class="products-desc-item">
            <div class="desc-item-text">
              <div class="desc-item-title">RAM</div>
              <div class="desc-item-value">4.0GB</div>
            </div>
          </div>
          <div class="products-desc-item">
            <div class="desc-item-text">
              <div class="desc-item-title">Storage</div>
              <div class="desc-item-value">60GB SSD</div>
            </div>
          </div>
          <div class="products-desc-item">
            <div class="desc-item-text">
              <div class="desc-item-title">Routing Profile</div>
              <div class="desc-item-value">Premium</div>
            </div>
          </div>
          <div class="products-desc-item">
            <div class="desc-item-text">
              <div class="desc-item-title">Customize</div>
              <div class="desc-item-value">RAM &amp; SSD</div>
            </div>
          </div>
        </div>
        <div class="cart-products-transfer-area">
          <div class="transfer-highspeed">
            <div class="highspeed-quota">1500GB</div>
            <div class="highspeed-text">@ 1Gbps</div>
          </div>
        </div>
      </form>
    </body></html>"""
    probed_267 = classify_pid_page(
        267,
        RawPageSnapshot(
            requested_url="https://www.dmit.io/cart.php?a=add&pid=267&language=english",
            final_url="https://www.dmit.io/cart.php?a=confproduct&i=0",
            http_status=200,
            title="Shopping Cart - DMIT, Inc.",
            html=live_instock_html,
            elapsed_ms=110,
        ),
    )
    assert probed_267.state == "in_stock"
    assert probed_267.name == "HKG.AS3.Pro.MINI"
    val_267 = score_product(
        name=probed_267.name or "",
        raw_specs=probed_267.raw_specs,
        cycles=probed_267.cycles,
    )
    assert val_267.region_code == "HKG"
    assert val_267.line_tier == "pro"
    assert val_267.hardware.cpu_cores == 2.0
    assert val_267.hardware.ram_gb == 4.0
    assert val_267.hardware.disk_gb == 60.0
    assert val_267.hardware.traffic_gb == 1500.0
    assert val_267.hardware.port_gbps == 1.0

    # 2. Unallocated PID #281 redirecting to /cart.php multi-product selector (with Out of Stock badges on other items)
    unallocated_281_html = """<!doctype html>
    <html><head><title>Shopping Cart - DMIT, Inc.</title></head>
    <body>
      <div id="order-standard_cart">
        <div class="cart-products-empty">No products Oops, there is nothing to chose.</div>
        <div class="cart-products-item hidden" gid="24" category="VOLUME">
          <div class="cart-products-box none-stock" pid="169">
            <div class="cart-products-title">LAX.AN5.T1.V2C2G</div>
            <div class="cart-products-qty">Out of Stock</div>
          </div>
        </div>
      </div>
    </body></html>"""
    probed_281 = classify_pid_page(
        281,
        RawPageSnapshot(
            requested_url="https://www.dmit.io/cart.php?a=add&pid=281&language=english",
            final_url="https://www.dmit.io/cart.php",
            http_status=200,
            title="Shopping Cart - DMIT, Inc.",
            html=unallocated_281_html,
            elapsed_ms=95,
        ),
    )
    assert probed_281.state == "not_found"

    # 3. Localized Chinese Cloudflare challenge title ('请稍候…') must classify as gated
    zh_gate = classify_pid_page(
        295,
        RawPageSnapshot(
            requested_url="https://www.dmit.io/cart.php?a=add&pid=295&language=english",
            final_url="https://www.dmit.io/cart.php?a=add&pid=295&language=english",
            http_status=200,
            title="请稍候…",
            html="<html><head><title>请稍候…</title></head><body></body></html>",
            elapsed_ms=35,
        ),
    )
    assert zh_gate.state == "gated"


def test_real_dmit_cart_2020_dom_four_digit_prices_and_antom_alipay_gateway() -> None:
    """Regression for live DMIT dmit_cart_2020 (.view-cart-box, $1798.80 4-digit prices, antom_alipay_cn, #useFullCreditOnCheckout)."""
    # 1. 4-digit uncomma'd USD prices MUST NOT truncate '$1798.80' -> '179.00'
    quotes = extract_cycle_quotes(
        """
        <form id="frmConfigureProduct">
          <select name="billingcycle" id="inputBillingcycle">
            <option value="monthly">$149.90 USD Monthly</option>
            <option value="quarterly">$449.70 USD Quarterly</option>
            <option value="semiannually">$899.40 USD Semi-Annually</option>
            <option value="annually">$1798.80 USD Annually</option>
          </select>
        </form>
        """
    )
    assert quotes["annually"].order_usd == Decimal("1798.80")
    assert quotes["annually"].annual_usd == Decimal("1798.80")

    # 2. Live DMIT dmit_cart_2020 /cart.php?a=view renders .view-cart-box sibling to empty .view-cart-items
    dmit_cart_html = """<!doctype html>
    <html><body>
      <div id="order-standard_cart">
        <button id="btnEmptyCart" type="button">Empty Cart</button>
        <form action="/cart.php?a=view" method="post">
          <div class="view-cart-box">
            <div class="product-name">
              HKG.AN5.Pro.MINI
              <div class="btns">
                <a class="btn btn-primary btn-sm" href="/cart.php?a=confproduct&amp;i=0">Edit</a>
                <button class="btn btn-danger btn-sm btn-remove-from-cart"
                        onclick="if (!window.__cfRLUnblockHandlers) return false; removeItem('p','0')"
                        type="button">Remove</button>
              </div>
            </div>
            <div class="cart-box-bottom">
              <div class="item-qty"></div>
              <div class="cart-box-price">
                <div class="price-text">$1798.80 USD Annually</div>
              </div>
            </div>
          </div>
          <div class="view-cart-items"></div>
        </form>
        <span id="recurring">
          <span id="recurringAnnually"><span class="cost">$1798.80 USD</span> Annually</span>
        </span>
        <span class="hidden" id="totalDueToday">$1798.80 USD</span>
        <div class="total-price-num checkout">$1798.80 USD</div>
        <a href="cart.php?a=checkout" id="checkout">Checkout</a>
      </div>
    </body></html>"""
    cart = parse_cart_view(dmit_cart_html)
    assert cart.is_empty is False
    assert len(cart.items) == 1
    assert cart.total_quantity == 1
    assert cart.items[0].title == "HKG.AN5.Pro.MINI"
    assert cart.total_due_today_usd == Decimal("1798.80")
    assert cart.recurring_by_cycle["annually"] == Decimal("1798.80")
    assert cart.remove_urls == ["cart.php?a=remove&r=p&i=0"]

    # 3. Live DMIT dmit_cart_2020 /cart.php?a=checkout gateway priority & #useFullCreditOnCheckout
    dmit_checkout_html = """<!doctype html>
    <html><body>
      <form id="frmCheckout" method="post" action="/cart.php?a=checkout">
        <input type="hidden" name="custtype" id="inputCustType" value="existing" />
        <input type="email" name="email" id="inputEmail" value="user@example.com" readonly="readonly" />
        <div id="applyCreditContainer" data-apply-credit="1">
          <input type="radio" name="applycredit" id="useFullCreditOnCheckout" value="1" checked />
          <input type="radio" name="applycredit" id="skipCreditOnCheckout" value="0" />
          Do not apply any credit from my credit balance of $2500.00 USD
        </div>
        <div id="paymentGatewaysContainer">
          <span class="radio-inline active">
            <div class="iradio_square-blue checked">
              <input type="radio" name="paymentmethod" value="stripe_next" data-payment-type="Invoices" class="payment-methods" checked />
            </div>
            Credit Card &amp; Others
          </span>
          <span class="radio-inline">
            <div class="iradio_square-blue">
              <input type="radio" name="paymentmethod" value="antom_alipay_cn" data-payment-type="Invoices" class="payment-methods" />
            </div>
            Alipay
          </span>
          <span class="radio-inline">
            <div class="iradio_square-blue">
              <input type="radio" name="paymentmethod" value="banktransfer" data-payment-type="Invoices" class="payment-methods" />
            </div>
            Manual Bank Transfer
          </span>
        </div>
        <div class="cc-input-container hidden" id="creditCardInputFields">
          <input type="tel" name="ccnumber" id="inputCardNumber" />
        </div>
        <span class="hidden" id="totalDueToday">$1798.80 USD</span>
        <div class="total-price-num checkout">$1798.80 USD</div>
        <input type="checkbox" name="accepttos" id="accepttos" />
        <button type="submit" id="btnCompleteOrder">Complete Order</button>
        <div class="alert alert-danger text-center gateway-errors hidden"></div>
        <div class="alert alert-danger hidden" id="generatePwLengthError">Please enter a number between 8 and 64</div>
      </form>
    </body></html>"""
    chk = parse_checkout_page(dmit_checkout_html)
    assert chk.is_logged_in is True
    assert chk.non_cc_gateways == ["stripe_next", "antom_alipay_cn", "banktransfer"]
    assert chk.recommended_gateway == "antom_alipay_cn"
    assert match_gateway_preference(chk.non_cc_gateways, "alipay") == "antom_alipay_cn"
    assert match_gateway_preference(chk.non_cc_gateways, "stripe") == "stripe_next"
    assert chk.has_full_credit is True
    assert chk.has_use_credit_option is True
    assert chk.credit_available_usd == Decimal("2500.00")
    assert chk.total_due_usd == Decimal("1798.80")
    assert extract_visible_validation_error(dmit_checkout_html) == ""

    # 4. Visible validation errors & unpaid invoice list recovery
    err_html = """
      <div class="alert alert-danger" id="containerProductValidationErrors">
        <ul><li>You must provide an SSH public key</li></ul>
      </div>
      <div class="alert alert-danger hidden" id="generatePwLengthError">Hidden modal text</div>
    """
    assert "You must provide an SSH public key" in extract_visible_validation_error(err_html)

    invoices_html = """
    <table id="tableInvoicesList">
      <tbody>
        <tr onclick="clickableSafeRedirect(event, 'viewinvoice.php?id=990101', false)">
          <td>990101</td><td>$49.90 USD</td><td><span class="status status-paid">Paid</span></td>
        </tr>
        <tr onclick="clickableSafeRedirect(event, 'viewinvoice.php?id=990205', false)">
          <td>990205</td><td>$49.90 USD</td><td><span class="status status-unpaid">Unpaid</span></td>
        </tr>
        <tr onclick="clickableSafeRedirect(event, 'viewinvoice.php?id=990188', false)">
          <td>990188</td><td>$36.90 USD</td><td><span class="status status-unpaid">Unpaid</span></td>
        </tr>
      </tbody>
    </table>
    """
    assert extract_latest_unpaid_invoice_id(invoices_html) == "990205"




