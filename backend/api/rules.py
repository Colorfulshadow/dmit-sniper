"""Single-PID Rules, Multi-Dimensional Value Rules, Presets, and <200ms Offline Simulator REST APIs."""

from __future__ import annotations

import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import ApiError, get_db, require_admin
from backend.domain.matcher import simulate_value_rule
from backend.domain.valuation import SEED_SPECIAL_PLANS, VALUE_RULE_PRESETS
from backend.infra.db.repositories import (
    OptimisticLockError,
    PidWatchRuleRepository,
    ProductRepository,
    ValueSnipeRuleRepository,
)

router = APIRouter(prefix="/api/v1", tags=["rules"])


class PidRuleCreatePayload(BaseModel):
    pid: int = Field(..., ge=1)
    mode: Literal["watch_only", "dry_run", "auto_buy"] = "watch_only"
    status: str = "armed"
    preferred_cycles: list[str] = Field(
        default_factory=lambda: ["annually", "biennially", "semiannually", "quarterly"]
    )
    max_order_usd: str | float | None = None
    expected_name: str | None = ""
    payment_policy: Literal["credit_or_manual", "manual_invoice", "credit_only"] = (
        "credit_or_manual"
    )
    custom_options: dict[str, Any] = Field(default_factory=dict)
    channels: list[str] = Field(
        default_factory=lambda: ["telegram", "bark", "webhook"]
    )
    version: int | None = None
    expected_version: int | None = None


class PidRulePatchPayload(BaseModel):
    id: int | None = None
    pid: int | None = None
    mode: Literal["watch_only", "dry_run", "auto_buy"] | None = None
    status: str | None = None
    preferred_cycles: list[str] | None = None
    max_order_usd: str | float | None = None
    expected_name: str | None = None
    payment_policy: Literal["credit_or_manual", "manual_invoice", "credit_only"] | None = None
    custom_options: dict[str, Any] | None = None
    channels: list[str] | None = None
    version: int | None = None
    expected_version: int | None = None


class ValueRuleCreatePayload(BaseModel):
    name: str | None = None
    preset_code: str | None = ""
    scope: Literal["special_and_new", "new_only", "all_catalog"] | None = None
    action: Literal["notify_only", "dry_run", "auto_buy"] = "notify_only"
    status: str = "armed"
    regions: list[str] | None = None
    tiers: list[str] | None = None
    include_keyword: str | None = None
    exclude_keyword: str | None = None
    min_cpu: float | None = None
    min_ram_gb: float | None = None
    min_disk_gb: float | None = None
    min_traffic_gb: float | None = None
    min_value_score: int | None = None
    max_annual_usd: str | float | None = None
    max_order_usd: str | float | None = None
    preferred_cycles: list[str] | None = None
    payment_policy: Literal["credit_or_manual", "manual_invoice", "credit_only"] | None = None
    max_orders: int | None = None
    armed_since_seq: int | None = None
    channels: list[str] = Field(
        default_factory=lambda: ["telegram", "bark", "webhook"]
    )


class ValueRulePatchPayload(BaseModel):
    id: int | None = None
    name: str | None = None
    preset_code: str | None = None
    scope: Literal["special_and_new", "new_only", "all_catalog"] | None = None
    action: Literal["notify_only", "dry_run", "auto_buy"] | None = None
    status: str | None = None
    regions: list[str] | None = None
    tiers: list[str] | None = None
    include_keyword: str | None = None
    exclude_keyword: str | None = None
    min_cpu: float | None = None
    min_ram_gb: float | None = None
    min_disk_gb: float | None = None
    min_traffic_gb: float | None = None
    min_value_score: int | None = None
    max_annual_usd: str | float | None = None
    max_order_usd: str | float | None = None
    preferred_cycles: list[str] | None = None
    payment_policy: Literal["credit_or_manual", "manual_invoice", "credit_only"] | None = None
    max_orders: int | None = None
    matched_orders_count: int | None = None
    channels: list[str] | None = None
    version: int | None = None
    expected_version: int | None = None


class SimulationPayload(BaseModel):
    name: str | None = None
    scope: Literal["special_and_new", "new_only", "all_catalog"] = "special_and_new"
    regions: list[str] = Field(default_factory=list)
    tiers: list[str] = Field(default_factory=list)
    include_keyword: str | None = ""
    exclude_keyword: str | None = ""
    min_cpu: float = 0.0
    min_ram_gb: float = 0.0
    min_disk_gb: float = 0.0
    min_traffic_gb: float = 0.0
    min_value_score: int = Field(default=0, ge=0, le=100)
    max_annual_usd: str | float | None = None
    max_order_usd: str | float | None = None
    preferred_cycles: list[str] = Field(
        default_factory=lambda: ["annually", "biennially", "semiannually", "quarterly"]
    )


def _norm_money_str(val: str | float | None) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


# ---------------------------------------------------------------------------
# Single-PID Watch / Snipe Rules (`/api/v1/pid-rules`)
# ---------------------------------------------------------------------------


@router.get("/pid-rules")
async def list_pid_rules(
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    status: str | None = Query(default=None),
    mode: str | None = Query(default=None),
) -> dict[str, Any]:
    rules = await PidWatchRuleRepository(session).list_rules(status=status, mode=mode)
    return {"items": [r.to_dict() for r in rules]}


@router.post("/pid-rules")
async def create_or_upsert_pid_rule(
    payload: PidRuleCreatePayload,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    max_ord = _norm_money_str(payload.max_order_usd)
    if payload.mode in ("dry_run", "auto_buy") and not max_ord:
        raise ApiError(400, "MISSING_MAX_ORDER_USD", "自动抢购与演练模式必须配置单笔金额上限 max_order_usd")

    exp_ver = payload.expected_version if payload.expected_version is not None else payload.version
    r_repo = PidWatchRuleRepository(session)
    p_repo = ProductRepository(session)

    try:
        rule = await r_repo.upsert_rule(
            payload.pid,
            mode=payload.mode,
            status=payload.status,
            preferred_cycles=payload.preferred_cycles,
            max_order_usd=max_ord,
            expected_name=(payload.expected_name or "").strip(),
            payment_policy=payload.payment_policy,
            custom_options=payload.custom_options,
            channels=payload.channels,
            expected_version=exp_ver,
        )
    except OptimisticLockError as exc:
        raise ApiError(409, "VERSION_CONFLICT", str(exc)) from exc

    # AC-04.2: Ensure watch_only, dry_run, and auto_buy rules all promote PID to high-frequency direct probe tier
    if rule.status == "armed":
        await p_repo.upsert_product(
            payload.pid,
            is_special=True,
            probe_tier="snipe",
        )

    return rule.to_dict()


async def _apply_pid_rule_patch(
    rule_id: int,
    payload: PidRulePatchPayload,
    session: AsyncSession,
) -> dict[str, Any]:
    repo = PidWatchRuleRepository(session)
    updates = payload.model_dump(
        exclude_unset=True,
        exclude={"id", "pid", "version", "expected_version"},
    )
    if "max_order_usd" in updates:
        updates["max_order_usd"] = _norm_money_str(updates["max_order_usd"])
    if "expected_name" in updates and updates["expected_name"] is None:
        updates["expected_name"] = ""

    exp_ver = payload.expected_version if payload.expected_version is not None else payload.version
    try:
        rule = await repo.update_rule(rule_id, expected_version=exp_ver, **updates)
    except OptimisticLockError as exc:
        raise ApiError(409, "VERSION_CONFLICT", str(exc)) from exc

    if rule is None:
        raise ApiError(404, "PID_RULE_NOT_FOUND", f"未找到单品规则 #{rule_id}")

    if rule.status == "armed":
        await ProductRepository(session).upsert_product(
            rule.pid,
            is_special=True,
            probe_tier="snipe",
        )
    return rule.to_dict()


@router.patch("/pid-rules/{rule_id}")
async def patch_pid_rule_by_id(
    rule_id: int,
    payload: PidRulePatchPayload,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await _apply_pid_rule_patch(rule_id, payload, session)


@router.patch("/pid-rules")
async def patch_pid_rule_root(
    payload: PidRulePatchPayload,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    target_id = payload.id
    if target_id is None and payload.pid is not None:
        existing = await PidWatchRuleRepository(session).get_by_pid(payload.pid)
        if existing is not None:
            target_id = existing.id
    if target_id is None:
        raise ApiError(400, "MISSING_RULE_ID", "请提供单品规则 id 或 pid")
    return await _apply_pid_rule_patch(target_id, payload, session)


@router.delete("/pid-rules/{rule_id}")
async def delete_pid_rule_by_id(
    rule_id: int,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    ok = await PidWatchRuleRepository(session).delete_rule(rule_id)
    if not ok:
        raise ApiError(404, "PID_RULE_NOT_FOUND", f"未找到单品规则 #{rule_id}")
    return {"deleted": True, "id": rule_id}


@router.delete("/pid-rules")
async def delete_pid_rule_query(
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    id: int | None = Query(default=None),
    pid: int | None = Query(default=None),
) -> dict[str, Any]:
    repo = PidWatchRuleRepository(session)
    if id is not None:
        ok = await repo.delete_rule(id)
        if not ok:
            raise ApiError(404, "PID_RULE_NOT_FOUND", f"未找到单品规则 #{id}")
        return {"deleted": True, "id": id}
    if pid is not None:
        ok = await repo.delete_by_pid(pid)
        if not ok:
            raise ApiError(404, "PID_RULE_NOT_FOUND", f"未找到 PID #{pid} 的单品规则")
        return {"deleted": True, "pid": pid}
    raise ApiError(400, "MISSING_RULE_ID", "删除单品规则需指定 id 或 pid")


# ---------------------------------------------------------------------------
# Multi-Dimensional Value Snipe Rules & Simulator (`/api/v1/value-rules`)
# ---------------------------------------------------------------------------


@router.get("/value-rules")
async def list_value_rules(
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    rules = await ValueSnipeRuleRepository(session).list_rules(status=status)
    return {
        "items": [r.to_dict() for r in rules],
        "presets": list(VALUE_RULE_PRESETS.values()),
    }


@router.post("/value-rules")
async def create_value_rule(
    payload: ValueRuleCreatePayload,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    preset_code = (payload.preset_code or "").strip()
    preset: dict[str, Any] = {}
    if preset_code:
        if preset_code not in VALUE_RULE_PRESETS:
            raise ApiError(400, "UNKNOWN_PRESET", f"未知的神机预设编码：{preset_code}")
        preset = dict(VALUE_RULE_PRESETS[preset_code])

    name = (payload.name or preset.get("name") or "").strip()
    if not name:
        raise ApiError(400, "MISSING_NAME", "请填写性价比规则名称")

    scope = payload.scope or preset.get("scope") or "special_and_new"
    regions = payload.regions if payload.regions is not None else list(preset.get("regions", []))
    tiers = payload.tiers if payload.tiers is not None else list(preset.get("tiers", []))
    include_kw = (
        payload.include_keyword
        if payload.include_keyword is not None
        else str(preset.get("include_keyword", ""))
    )
    exclude_kw = (
        payload.exclude_keyword
        if payload.exclude_keyword is not None
        else str(preset.get("exclude_keyword", ""))
    )
    min_cpu = payload.min_cpu if payload.min_cpu is not None else float(preset.get("min_cpu", 0.0))
    min_ram = (
        payload.min_ram_gb if payload.min_ram_gb is not None else float(preset.get("min_ram_gb", 0.0))
    )
    min_disk = (
        payload.min_disk_gb
        if payload.min_disk_gb is not None
        else float(preset.get("min_disk_gb", 0.0))
    )
    min_traffic = (
        payload.min_traffic_gb
        if payload.min_traffic_gb is not None
        else float(preset.get("min_traffic_gb", 0.0))
    )
    min_score = (
        payload.min_value_score
        if payload.min_value_score is not None
        else int(preset.get("min_value_score", 80))
    )
    max_ann = _norm_money_str(
        payload.max_annual_usd
        if payload.max_annual_usd is not None
        else preset.get("max_annual_usd")
    )
    max_ord = _norm_money_str(
        payload.max_order_usd
        if payload.max_order_usd is not None
        else preset.get("max_order_usd")
    )
    pref_cycles = (
        payload.preferred_cycles
        if payload.preferred_cycles is not None
        else list(
            preset.get(
                "preferred_cycles",
                ["annually", "biennially", "semiannually", "quarterly"],
            )
        )
    )
    pay_policy = (
        payload.payment_policy
        or preset.get("payment_policy")
        or "credit_or_manual"
    )
    max_orders = (
        payload.max_orders if payload.max_orders is not None else int(preset.get("max_orders", 1))
    )
    armed_seq = (
        payload.armed_since_seq
        if payload.armed_since_seq is not None
        else (int(time.time()) if scope == "new_only" else 0)
    )

    rule = await ValueSnipeRuleRepository(session).create_rule(
        name=name,
        preset_code=preset_code,
        scope=scope,
        action=payload.action,
        status=payload.status,
        regions=regions,
        tiers=tiers,
        include_keyword=include_kw,
        exclude_keyword=exclude_kw,
        min_cpu=min_cpu,
        min_ram_gb=min_ram,
        min_disk_gb=min_disk,
        min_traffic_gb=min_traffic,
        min_value_score=min_score,
        max_annual_usd=max_ann,
        max_order_usd=max_ord,
        preferred_cycles=pref_cycles,
        payment_policy=pay_policy,
        max_orders=max_orders,
        armed_since_seq=armed_seq,
        channels=payload.channels,
    )
    return rule.to_dict()


async def _apply_value_rule_patch(
    rule_id: int,
    payload: ValueRulePatchPayload,
    session: AsyncSession,
) -> dict[str, Any]:
    updates = payload.model_dump(
        exclude_unset=True,
        exclude={"id", "version", "expected_version"},
    )
    if "max_annual_usd" in updates:
        updates["max_annual_usd"] = _norm_money_str(updates["max_annual_usd"])
    if "max_order_usd" in updates:
        updates["max_order_usd"] = _norm_money_str(updates["max_order_usd"])
    if "include_keyword" in updates and updates["include_keyword"] is None:
        updates["include_keyword"] = ""
    if "exclude_keyword" in updates and updates["exclude_keyword"] is None:
        updates["exclude_keyword"] = ""

    exp_ver = payload.expected_version if payload.expected_version is not None else payload.version
    try:
        rule = await ValueSnipeRuleRepository(session).update_rule(
            rule_id,
            expected_version=exp_ver,
            **updates,
        )
    except OptimisticLockError as exc:
        raise ApiError(409, "VERSION_CONFLICT", str(exc)) from exc

    if rule is None:
        raise ApiError(404, "VALUE_RULE_NOT_FOUND", f"未找到性价比规则 #{rule_id}")
    return rule.to_dict()


@router.patch("/value-rules/{rule_id}")
async def patch_value_rule_by_id(
    rule_id: int,
    payload: ValueRulePatchPayload,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await _apply_value_rule_patch(rule_id, payload, session)


@router.patch("/value-rules")
async def patch_value_rule_root(
    payload: ValueRulePatchPayload,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if payload.id is None:
        raise ApiError(400, "MISSING_RULE_ID", "更新性价比规则需指定 id")
    return await _apply_value_rule_patch(payload.id, payload, session)


@router.delete("/value-rules/{rule_id}")
async def delete_value_rule_by_id(
    rule_id: int,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    ok = await ValueSnipeRuleRepository(session).delete_rule(rule_id)
    if not ok:
        raise ApiError(404, "VALUE_RULE_NOT_FOUND", f"未找到性价比规则 #{rule_id}")
    return {"deleted": True, "id": rule_id}


@router.delete("/value-rules")
async def delete_value_rule_query(
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    id: int | None = Query(default=None),
) -> dict[str, Any]:
    if id is None:
        raise ApiError(400, "MISSING_RULE_ID", "删除性价比规则需指定 id")
    ok = await ValueSnipeRuleRepository(session).delete_rule(id)
    if not ok:
        raise ApiError(404, "VALUE_RULE_NOT_FOUND", f"未找到性价比规则 #{id}")
    return {"deleted": True, "id": id}


@router.post("/value-rules/simulate")
async def simulate_value_rule_endpoint(
    payload: SimulationPayload,
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    products = await ProductRepository(session).list_products()
    source_items: list[Any] = list(products) if products else list(SEED_SPECIAL_PLANS)

    criteria_dict = payload.model_dump()
    criteria_dict["max_annual_usd"] = _norm_money_str(payload.max_annual_usd)
    criteria_dict["max_order_usd"] = _norm_money_str(payload.max_order_usd)

    report = simulate_value_rule(criteria_dict, source_items)
    result = report.to_dict()

    # Enrich matched items with alias fields expected by frontend SimulatedMatchedItem
    for item in result["matched"]:
        item["best_cycle"] = item.get("selected_cycle")
        item["min_annual_usd"] = item.get("annual_usd")

    return result
