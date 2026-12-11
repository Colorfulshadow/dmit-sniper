"""Idempotent database seeder for 11 classic special PIDs, control rows, and encrypted settings."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import secrets
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import Settings
from backend.core.security import SecretManager, hash_password
from backend.domain.valuation import (
    extract_cycle_quotes,
    score_product,
    select_best_cycle,
)
from backend.infra.db.models import (
    BrowserSessionStateModel,
    PidFrontierStateModel,
    ProductModel,
    SystemSettingModel,
)

SENSITIVE_SETTING_KEYS: frozenset[str] = frozenset(
    {
        "TELEGRAM_BOT_TOKEN",
        "BARK_URL",
        "WEBHOOK_URL",
        "NTFY_TOKEN",
        "DMIT_PROXY_URL",
        "INBOUND_WEBHOOK_TOKEN",
    }
)

INTERNAL_HIDDEN_SETTING_KEYS: frozenset[str] = frozenset(
    {
        "admin_password_hash",
        "feed_token",
    }
)


@dataclass(slots=True, frozen=True)
class SeedPlanSpec:
    pid: int
    name: str
    region_code: str
    line_tier: str
    cpu_cores: float
    ram_gb: float
    disk_gb: float
    traffic_gb: float
    port_gbps: float
    raw_specs: str
    ref_cycle: str
    ref_order_usd: str
    ref_annual_usd: float


CLASSIC_SPECIAL_SEED_PLANS: tuple[SeedPlanSpec, ...] = (
    SeedPlanSpec(
        pid=186,
        name="LAX.AN4.Pro.MALIBU",
        region_code="LAX",
        line_tier="pro",
        cpu_cores=1.0,
        ram_gb=1.0,
        disk_gb=20.0,
        traffic_gb=1000.0,
        port_gbps=1.0,
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        ref_cycle="annually",
        ref_order_usd="49.90",
        ref_annual_usd=49.90,
    ),
    SeedPlanSpec(
        pid=183,
        name="LAX.AN4.Pro.WEE",
        region_code="LAX",
        line_tier="pro",
        cpu_cores=1.0,
        ram_gb=1.0,
        disk_gb=10.0,
        traffic_gb=500.0,
        port_gbps=0.5,
        raw_specs="1 vCPU · 1 GB RAM · 10 GB SSD · 500 GB · 500 Mbps",
        ref_cycle="annually",
        ref_order_usd="36.90",
        ref_annual_usd=36.90,
    ),
    SeedPlanSpec(
        pid=188,
        name="LAX.AN4.EB.WEE",
        region_code="LAX",
        line_tier="eb",
        cpu_cores=1.0,
        ram_gb=1.0,
        disk_gb=20.0,
        traffic_gb=1000.0,
        port_gbps=1.0,
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        ref_cycle="annually",
        ref_order_usd="39.90",
        ref_annual_usd=39.90,
    ),
    SeedPlanSpec(
        pid=189,
        name="LAX.AN4.EB.CORONA",
        region_code="LAX",
        line_tier="eb",
        cpu_cores=1.0,
        ram_gb=2.0,
        disk_gb=20.0,
        traffic_gb=2000.0,
        port_gbps=2.0,
        raw_specs="1 vCPU · 2 GB RAM · 20 GB SSD · 2000 GB · 2 Gbps",
        ref_cycle="annually",
        ref_order_usd="49.90",
        ref_annual_usd=49.90,
    ),
    SeedPlanSpec(
        pid=152,
        name="LAX.AN4.Pro.TINY",
        region_code="LAX",
        line_tier="pro",
        cpu_cores=1.0,
        ram_gb=1.0,
        disk_gb=20.0,
        traffic_gb=800.0,
        port_gbps=1.0,
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 800 GB · 1 Gbps",
        ref_cycle="quarterly",
        ref_order_usd="28.88",
        ref_annual_usd=115.52,
    ),
    SeedPlanSpec(
        pid=182,
        name="LAX.AN4.Pro.Pocket",
        region_code="LAX",
        line_tier="pro",
        cpu_cores=2.0,
        ram_gb=2.0,
        disk_gb=20.0,
        traffic_gb=1200.0,
        port_gbps=2.0,
        raw_specs="2 vCPU · 2 GB RAM · 20 GB SSD · 1200 GB · 2 Gbps",
        ref_cycle="quarterly",
        ref_order_usd="39.90",
        ref_annual_usd=159.60,
    ),
    SeedPlanSpec(
        pid=199,
        name="HKG.AN4.Pro.TINY",
        region_code="HKG",
        line_tier="pro",
        cpu_cores=1.0,
        ram_gb=1.0,
        disk_gb=20.0,
        traffic_gb=400.0,
        port_gbps=0.5,
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 400 GB · 500 Mbps",
        ref_cycle="quarterly",
        ref_order_usd="79.90",
        ref_annual_usd=319.60,
    ),
    SeedPlanSpec(
        pid=204,
        name="HKG.AN4.EB.WEE",
        region_code="HKG",
        line_tier="eb",
        cpu_cores=1.0,
        ram_gb=1.0,
        disk_gb=20.0,
        traffic_gb=1000.0,
        port_gbps=1.0,
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        ref_cycle="annually",
        ref_order_usd="89.90",
        ref_annual_usd=89.90,
    ),
    SeedPlanSpec(
        pid=212,
        name="TYO.AN4.Pro.TINY",
        region_code="TYO",
        line_tier="pro",
        cpu_cores=1.0,
        ram_gb=1.0,
        disk_gb=20.0,
        traffic_gb=500.0,
        port_gbps=0.5,
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 500 GB · 500 Mbps",
        ref_cycle="quarterly",
        ref_order_usd="69.90",
        ref_annual_usd=279.60,
    ),
    SeedPlanSpec(
        pid=215,
        name="TYO.AN4.EB.WEE",
        region_code="TYO",
        line_tier="eb",
        cpu_cores=1.0,
        ram_gb=1.0,
        disk_gb=20.0,
        traffic_gb=1000.0,
        port_gbps=1.0,
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        ref_cycle="annually",
        ref_order_usd="79.90",
        ref_annual_usd=79.90,
    ),
    SeedPlanSpec(
        pid=218,
        name="SJC.T1.WEE",
        region_code="SJC",
        line_tier="t1",
        cpu_cores=1.0,
        ram_gb=1.0,
        disk_gb=20.0,
        traffic_gb=4000.0,
        port_gbps=4.0,
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 4000 GB · 4 Gbps",
        ref_cycle="annually",
        ref_order_usd="36.90",
        ref_annual_usd=36.90,
    ),
)

_BASE_MARKET_REF: dict[str, dict[str, float]] = {
    "LAX": {"pro": 155.0, "eb": 115.0, "t1": 60.0, "other": 80.0},
    "HKG": {"pro": 340.0, "eb": 185.0, "t1": 80.0, "other": 110.0},
    "TYO": {"pro": 310.0, "eb": 170.0, "t1": 75.0, "other": 100.0},
    "SJC": {"pro": 145.0, "eb": 105.0, "t1": 55.0, "other": 75.0},
    "OTHER": {"pro": 145.0, "eb": 105.0, "t1": 55.0, "other": 75.0},
}


def _compute_baseline_score(plan: SeedPlanSpec) -> tuple[int, str]:
    """Deterministic baseline score matching 03-数据与接口.md §1.4 item 3."""
    region_table = _BASE_MARKET_REF.get(plan.region_code, _BASE_MARKET_REF["OTHER"])
    base_ref = region_table.get(plan.line_tier, region_table["other"])

    cpu_adj = min(140.0, max(0.0, plan.cpu_cores - 1.0) * 28.0)
    ram_adj = (
        -6.0
        if (0.0 < plan.ram_gb < 1.0)
        else min(120.0, max(0.0, plan.ram_gb - 1.0) * 18.0)
    )
    disk_adj = min(60.0, max(0.0, plan.disk_gb - 20.0) * 0.45)
    if plan.region_code in {"HKG", "TYO"} and plan.line_tier == "pro":
        traffic_adj = min(80.0, max(0.0, plan.traffic_gb - 500.0) * 0.06)
    else:
        traffic_adj = min(60.0, max(0.0, plan.traffic_gb - 800.0) * 0.025)
    port_adj = min(20.0, max(0.0, plan.port_gbps - 1.0) * 4.0)

    ref_annual = max(
        30.0,
        base_ref + cpu_adj + ram_adj + disk_adj + traffic_adj + port_adj,
    )
    ratio = ref_annual / max(0.01, plan.ref_annual_usd)

    if ratio <= 0.5:
        raw_score = (ratio / 0.5) * 35.0
    elif ratio <= 1.0:
        raw_score = 35.0 + ((ratio - 0.5) / 0.5) * 35.0
    elif ratio <= 1.5:
        raw_score = 70.0 + ((ratio - 1.0) / 0.5) * 13.0
    elif ratio <= 2.5:
        raw_score = 83.0 + ((ratio - 1.5) / 1.0) * 11.0
    else:
        raw_score = min(98.0, 94.0 + (ratio - 2.5) * 2.5)

    if ratio >= 2.0:
        if plan.line_tier == "pro":
            raw_score += 2.0
        elif plan.line_tier == "eb":
            raw_score += 1.0

    score = max(1, min(100, round(raw_score)))
    if plan.line_tier == "t1" and ratio < 3.0:
        score = min(score, 86)

    if score >= 88:
        grade = "S"
    elif score >= 75:
        grade = "A"
    elif score >= 60:
        grade = "B"
    else:
        grade = "C"
    return score, grade


_DB_DIR = Path(__file__).resolve().parent
LIVE_UNALLOCATED_MIN_PID = 275


def load_extended_pre280_catalog() -> list[dict[str, Any]]:
    """Load and merge web-researched `dmit_pids_catalog.json` + live-scraped `dmit_storefront_catalog.json`."""
    by_pid: dict[int, dict[str, Any]] = {}

    # 1. Historical / web-researched special & legacy DMIT PIDs (compiled in dmit_pids_catalog.json)
    web_path = _DB_DIR / "dmit_pids_catalog.json"
    if web_path.is_file():
        try:
            raw_web = json.loads(web_path.read_text(encoding="utf-8"))
            if isinstance(raw_web, list):
                for entry in raw_web:
                    if not isinstance(entry, dict) or "pid" not in entry:
                        continue
                    pid = int(entry["pid"])
                    # Exclude >= 275 which are verified unallocated (`not_found`) on live dmit.io
                    if 1 <= pid < LIVE_UNALLOCATED_MIN_PID:
                        by_pid[pid] = dict(entry)
        except Exception:
            pass

    # 2. Classic 11 special seeds fallback for hidden special plans not on public /cart.php
    for plan in CLASSIC_SPECIAL_SEED_PLANS:
        if plan.pid < LIVE_UNALLOCATED_MIN_PID and plan.pid not in by_pid:
            by_pid[plan.pid] = {
                "pid": plan.pid,
                "name": plan.name,
                "is_special": True,
                "stock_status": "unknown",
                "region_code": plan.region_code,
                "line_tier": plan.line_tier,
                "cpu_cores": plan.cpu_cores,
                "ram_gb": plan.ram_gb,
                "disk_gb": plan.disk_gb,
                "traffic_gb": plan.traffic_gb,
                "port_gbps": plan.port_gbps,
                "raw_specs": plan.raw_specs,
                "ref_cycle": plan.ref_cycle,
                "ref_order_usd": plan.ref_order_usd,
                "ref_annual_usd": plan.ref_annual_usd,
            }

    # 3. Authoritative live DMIT /cart.php storefront catalog (91 verified active/OOS plans 58..274)
    storefront_path = _DB_DIR / "dmit_storefront_catalog.json"
    if storefront_path.is_file():
        try:
            raw_store = json.loads(storefront_path.read_text(encoding="utf-8"))
            if isinstance(raw_store, list):
                for entry in raw_store:
                    if not isinstance(entry, dict) or "pid" not in entry:
                        continue
                    pid = int(entry["pid"])
                    if 1 <= pid < LIVE_UNALLOCATED_MIN_PID:
                        by_pid[pid] = dict(entry)
        except Exception:
            pass

    return [by_pid[p] for p in sorted(by_pid)]


def _bool_str(val: bool) -> str:
    return "true" if val else "false"


async def seed_database(
    session: AsyncSession,
    settings: Settings,
    secret_manager: SecretManager | None = None,
    *,
    include_extended_catalog: bool = False,
) -> dict[str, Any]:
    """Idempotently seed 11 classic special PIDs (plus optional full pre-280 catalog), control tables, and settings."""
    now_ts = int(time.time())
    secrets_mgr = secret_manager or SecretManager.from_settings(settings)

    # 1. Seed 11 classic special PIDs (03-数据与接口.md §1.4)
    existing_rows = (await session.scalars(select(ProductModel))).all()
    repaired_cycle_pids: list[int] = []
    for row in existing_rows:
        if not row.cycles_json or row.cycles_json == "{}":
            continue
        try:
            stored_cycles = json.loads(row.cycles_json)
        except Exception:
            continue
        if not isinstance(stored_cycles, dict) or not stored_cycles:
            continue
        re_entries: list[tuple[str | None, str]] = []
        changed = False
        for c_key, c_val in stored_cycles.items():
            if not isinstance(c_val, dict):
                continue
            raw_lbl = str(c_val.get("raw_label") or "").strip()
            if not raw_lbl:
                continue
            reparsed = extract_cycle_quotes([(str(c_key), raw_lbl)])
            q = reparsed.get(str(c_key)) or next(iter(reparsed.values()), None)
            if q is not None:
                re_entries.append((q.cycle, raw_lbl))
                if (
                    str(q.order_usd) != str(c_val.get("order_usd"))
                    or str(q.annual_usd) != str(c_val.get("annual_usd"))
                ):
                    changed = True
        if changed and re_entries:
            fresh_quotes = extract_cycle_quotes(re_entries)
            if fresh_quotes:
                best_q = select_best_cycle(fresh_quotes)
                val_res = score_product(
                    name=row.name,
                    raw_specs=row.raw_specs,
                    cycles=fresh_quotes,
                    region_code=row.region_code,
                    line_tier=row.line_tier,
                )
                row.cycles_json = json.dumps(
                    {
                        k: {
                            "cycle": q.cycle,
                            "raw_label": q.raw_label,
                            "order_usd": str(q.order_usd),
                            "annual_usd": str(q.annual_usd),
                        }
                        for k, q in fresh_quotes.items()
                    },
                    ensure_ascii=False,
                )
                if best_q is not None:
                    row.min_annual_usd = float(best_q.annual_usd)
                    row.best_cycle = best_q.cycle
                row.value_score = val_res.value_score
                row.value_grade = val_res.value_grade
                repaired_cycle_pids.append(row.pid)

    existing_by_pid: dict[int, ProductModel] = {row.pid: row for row in existing_rows}
    existing_pids = set(existing_by_pid)
    inserted_pids: list[int] = []

    for plan in CLASSIC_SPECIAL_SEED_PLANS:
        if plan.pid in existing_pids:
            continue
        score, grade = _compute_baseline_score(plan)
        cycles_payload = {
            plan.ref_cycle: {
                "cycle": plan.ref_cycle,
                "raw_label": f"${plan.ref_order_usd} USD ({plan.ref_cycle})",
                "order_usd": plan.ref_order_usd,
                "annual_usd": f"{plan.ref_annual_usd:.2f}",
            }
        }
        model = ProductModel(
            pid=plan.pid,
            name=plan.name,
            is_special=True,
            probe_tier="watchlist",
            stock_status="unknown",
            region_code=plan.region_code,
            line_tier=plan.line_tier,
            cpu_cores=plan.cpu_cores,
            ram_gb=plan.ram_gb,
            disk_gb=plan.disk_gb,
            traffic_gb=plan.traffic_gb,
            port_gbps=plan.port_gbps,
            raw_specs=plan.raw_specs,
            cycles_json=json.dumps(cycles_payload, ensure_ascii=False),
            options_json="{}",
            min_annual_usd=plan.ref_annual_usd,
            best_cycle=plan.ref_cycle,
            value_score=score,
            value_grade=grade,
            discovery_source="seed",
            first_seen_at=now_ts,
        )
        session.add(model)
        existing_by_pid[plan.pid] = model
        existing_pids.add(plan.pid)
        inserted_pids.append(plan.pid)

    extended_upserted_pids: list[int] = []
    max_seed_pid = max(p.pid for p in CLASSIC_SPECIAL_SEED_PLANS)  # 218

    if include_extended_catalog:
        extended_entries = load_extended_pre280_catalog()
        for entry in extended_entries:
            pid = int(entry["pid"])
            max_seed_pid = max(max_seed_pid, pid)
            ref_cycle = str(entry.get("ref_cycle") or "annually")
            ref_order_usd = str(entry.get("ref_order_usd") or "0.00")
            ref_annual_usd = float(entry.get("ref_annual_usd") or 0.0)
            is_special = bool(entry.get("is_special", False))
            spec_obj = SeedPlanSpec(
                pid=pid,
                name=str(entry.get("name") or f"DMIT PID {pid}"),
                region_code=str(entry.get("region_code") or "OTHER"),
                line_tier=str(entry.get("line_tier") or "other"),
                cpu_cores=float(entry.get("cpu_cores") or 0.0),
                ram_gb=float(entry.get("ram_gb") or 0.0),
                disk_gb=float(entry.get("disk_gb") or 0.0),
                traffic_gb=float(entry.get("traffic_gb") or 0.0),
                port_gbps=float(entry.get("port_gbps") or 0.0),
                raw_specs=str(entry.get("raw_specs") or ""),
                ref_cycle=ref_cycle,
                ref_order_usd=ref_order_usd,
                ref_annual_usd=max(0.01, ref_annual_usd),
            )
            score, grade = _compute_baseline_score(spec_obj)
            cycles_payload = {
                ref_cycle: {
                    "cycle": ref_cycle,
                    "raw_label": f"${ref_order_usd} USD ({ref_cycle})",
                    "order_usd": ref_order_usd,
                    "annual_usd": f"{ref_annual_usd:.2f}",
                }
            }
            target_tier = "watchlist" if is_special else "catalog"
            existing_prod = existing_by_pid.get(pid)
            if existing_prod is None:
                new_prod = ProductModel(
                    pid=pid,
                    name=spec_obj.name,
                    is_special=is_special,
                    probe_tier=target_tier,
                    stock_status=str(entry.get("stock_status") or "unknown"),
                    region_code=spec_obj.region_code,
                    line_tier=spec_obj.line_tier,
                    cpu_cores=spec_obj.cpu_cores,
                    ram_gb=spec_obj.ram_gb,
                    disk_gb=spec_obj.disk_gb,
                    traffic_gb=spec_obj.traffic_gb,
                    port_gbps=spec_obj.port_gbps,
                    raw_specs=spec_obj.raw_specs,
                    cycles_json=json.dumps(cycles_payload, ensure_ascii=False),
                    options_json="{}",
                    min_annual_usd=ref_annual_usd if ref_annual_usd > 0 else None,
                    best_cycle=ref_cycle,
                    value_score=score,
                    value_grade=grade,
                    discovery_source="catalog" if not is_special else "seed",
                    first_seen_at=now_ts,
                )
                session.add(new_prod)
                existing_by_pid[pid] = new_prod
                existing_pids.add(pid)
                extended_upserted_pids.append(pid)
            else:
                # Hydrate placeholder or missing-spec rows (`DMIT PID XXX` or `cpu_cores == 0`)
                needs_hydration = (
                    existing_prod.name.startswith("DMIT PID ")
                    or not existing_prod.raw_specs
                    or float(existing_prod.cpu_cores or 0.0) == 0.0
                )
                if needs_hydration:
                    existing_prod.name = spec_obj.name
                    existing_prod.is_special = is_special
                    existing_prod.probe_tier = target_tier
                    existing_prod.region_code = spec_obj.region_code
                    existing_prod.line_tier = spec_obj.line_tier
                    existing_prod.cpu_cores = spec_obj.cpu_cores
                    existing_prod.ram_gb = spec_obj.ram_gb
                    existing_prod.disk_gb = spec_obj.disk_gb
                    existing_prod.traffic_gb = spec_obj.traffic_gb
                    existing_prod.port_gbps = spec_obj.port_gbps
                    existing_prod.raw_specs = spec_obj.raw_specs
                    if not existing_prod.min_annual_usd and ref_annual_usd > 0:
                        existing_prod.cycles_json = json.dumps(cycles_payload, ensure_ascii=False)
                        existing_prod.min_annual_usd = ref_annual_usd
                        existing_prod.best_cycle = ref_cycle
                    existing_prod.value_score = score
                    existing_prod.value_grade = grade
                    extended_upserted_pids.append(pid)

    # 2. Seed browser_session_state(id=1)
    browser_state = await session.get(BrowserSessionStateModel, 1)
    if browser_state is None:
        session.add(
            BrowserSessionStateModel(
                id=1,
                health_status="unconfigured",
                masked_email="",
                credit_balance_usd=None,
                cart_item_count=0,
                available_gateways_json="[]",
                updated_at=now_ts,
            )
        )

    # 3. Seed pid_frontier_state(id=1, max_known_valid_pid=max_seed_pid, frontier_window_size=15)
    frontier_state = await session.get(PidFrontierStateModel, 1)
    if frontier_state is None:
        session.add(
            PidFrontierStateModel(
                id=1,
                max_known_valid_pid=max_seed_pid,
                frontier_window_size=settings.FRONTIER_WINDOW_SIZE,
                cursor_pid=max_seed_pid + 1,
                probed_empty_pids_json="{}",
                seen_announcements_json="{}",
                updated_at=now_ts,
            )
        )
    elif frontier_state.max_known_valid_pid < max_seed_pid:
        frontier_state.max_known_valid_pid = max_seed_pid
        if frontier_state.cursor_pid <= max_seed_pid:
            frontier_state.cursor_pid = max_seed_pid + 1
        frontier_state.updated_at = now_ts

    # 4. Seed system_settings (admin password hash, feed_token, grouped settings, Fernet secrets)
    existing_settings_rows = (
        await session.scalars(select(SystemSettingModel))
    ).all()
    existing_settings: dict[str, SystemSettingModel] = {
        row.key: row for row in existing_settings_rows
    }

    initial_entries: list[tuple[str, str, str, bool]] = [
        # Auth & feed
        ("admin_username", "auth", settings.ADMIN_USERNAME, False),
        ("admin_password_hash", "auth", hash_password(settings.ADMIN_PASSWORD), False),
        ("feed_token", "auth", secrets.token_urlsafe(24), True),
        # Scheduler
        ("SCHEDULER_PAUSED", "scheduler", _bool_str(settings.SCHEDULER_PAUSED), False),
        ("SNIPE_POLL_SECONDS", "scheduler", str(settings.SNIPE_POLL_SECONDS), False),
        ("WATCHLIST_POLL_SECONDS", "scheduler", str(settings.WATCHLIST_POLL_SECONDS), False),
        (
            "SPECIAL_LOW_POLL_SECONDS",
            "scheduler",
            str(settings.SPECIAL_LOW_POLL_SECONDS),
            False,
        ),
        (
            "ANNOUNCEMENT_POLL_SECONDS",
            "scheduler",
            str(settings.ANNOUNCEMENT_POLL_SECONDS),
            False,
        ),
        ("CATALOG_POLL_SECONDS", "scheduler", str(settings.CATALOG_POLL_SECONDS), False),
        ("REGULAR_POLL_SECONDS", "scheduler", str(settings.REGULAR_POLL_SECONDS), False),
        (
            "ENABLE_FRONTIER_EXPLORER",
            "scheduler",
            _bool_str(settings.ENABLE_FRONTIER_EXPLORER),
            False,
        ),
        ("FRONTIER_WINDOW_SIZE", "scheduler", str(settings.FRONTIER_WINDOW_SIZE), False),
        # Checkout
        ("ENABLE_LIVE_ORDERS", "checkout", _bool_str(settings.ENABLE_LIVE_ORDERS), False),
        ("DEFAULT_PAYMENT_GATEWAY", "checkout", settings.DEFAULT_PAYMENT_GATEWAY, False),
        ("AUTO_CLEAR_CART", "checkout", _bool_str(settings.AUTO_CLEAR_CART), False),
        (
            "GLOBAL_DAILY_ORDER_LIMIT",
            "checkout",
            str(settings.GLOBAL_DAILY_ORDER_LIMIT),
            False,
        ),
        # Browser & proxy
        ("DMIT_PROXY_URL", "browser", settings.DMIT_PROXY_URL, True),
        ("LINUX_ENABLE_XVFB", "browser", _bool_str(settings.LINUX_ENABLE_XVFB), False),
        ("LINUX_ENABLE_NOVNC", "browser", _bool_str(settings.LINUX_ENABLE_NOVNC), False),
        # Notifications & inbound webhook
        ("TELEGRAM_BOT_TOKEN", "notifications", settings.TELEGRAM_BOT_TOKEN, True),
        ("TELEGRAM_CHAT_ID", "notifications", settings.TELEGRAM_CHAT_ID, False),
        ("TELEGRAM_THREAD_ID", "notifications", settings.TELEGRAM_THREAD_ID, False),
        (
            "TELEGRAM_ENABLE_COMMANDS",
            "notifications",
            _bool_str(settings.TELEGRAM_ENABLE_COMMANDS),
            False,
        ),
        ("TELEGRAM_ALLOWED_IDS", "notifications", settings.TELEGRAM_ALLOWED_IDS, False),
        ("BARK_URL", "notifications", settings.BARK_URL, True),
        ("BARK_LEVEL", "notifications", settings.BARK_LEVEL, False),
        ("WEBHOOK_URL", "notifications", settings.WEBHOOK_URL, True),
        ("WEBHOOK_FORMAT", "notifications", settings.WEBHOOK_FORMAT, False),
        ("NTFY_TOKEN", "notifications", settings.NTFY_TOKEN, True),
        ("INBOUND_WEBHOOK_TOKEN", "notifications", settings.INBOUND_WEBHOOK_TOKEN, True),
    ]

    seeded_settings_keys: list[str] = []
    for key, group_name, raw_val, should_encrypt in initial_entries:
        existing = existing_settings.get(key)
        if existing is None:
            stored_text = (
                secrets_mgr.encrypt(raw_val) if (should_encrypt and raw_val) else raw_val
            )
            session.add(
                SystemSettingModel(
                    key=key,
                    group_name=group_name,
                    value_text=stored_text,
                    is_encrypted=should_encrypt,
                    version=1,
                    updated_at=now_ts,
                )
            )
            seeded_settings_keys.append(key)
        elif should_encrypt and not existing.value_text and raw_val:
            # Populate previously blank secret if user later added it via .env
            existing.value_text = secrets_mgr.encrypt(raw_val)
            existing.is_encrypted = True
            existing.version += 1
            existing.updated_at = now_ts

    await session.flush()
    return {
        "inserted_seed_pids": inserted_pids,
        "extended_upserted_pids": extended_upserted_pids,
        "repaired_cycle_pids": repaired_cycle_pids,
        "total_seed_plans": len(CLASSIC_SPECIAL_SEED_PLANS),
        "seeded_settings_keys": seeded_settings_keys,
    }
