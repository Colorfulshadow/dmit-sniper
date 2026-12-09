"""Grouped encrypted system settings, notification connectivity test, and JSON rules backup APIs."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import (
    ApiError,
    get_db,
    get_db_manager,
    get_event_bus,
    get_notification_hub,
    get_scheduler,
    get_secret_manager,
    require_admin,
)
from backend.core.events import AsyncEventBus
from backend.core.security import SecretManager
from backend.infra.db import (
    PidWatchRuleRepository,
    ProductRepository,
    SystemSettingsRepository,
    ValueSnipeRuleRepository,
)
from backend.infra.notify import NotificationDeliveryError, NotificationHub

router = APIRouter(prefix="/api/v1", tags=["settings", "notifications", "backup"])

_WRAPPER_KEYS = frozenset({"settings", "groups", "items"})


def _format_settings_response(
    grouped: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    flat_items: list[dict[str, Any]] = []
    for entries in grouped.values():
        flat_items.extend(entries)
    return {
        "groups": grouped,
        "items": flat_items,
    }


@router.get("/settings")
async def get_settings_endpoint(
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    secret_manager: SecretManager = Depends(get_secret_manager),
) -> dict[str, Any]:
    """Read grouped system settings; all encrypted secrets are strictly masked (AC-14.1)."""
    repo = SystemSettingsRepository(session, secret_manager)
    grouped = await repo.get_grouped_settings()
    return _format_settings_response(grouped)


@router.patch("/settings")
async def patch_settings_endpoint(
    request: Request,
    payload: dict[str, Any] = Body(...),
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
    secret_manager: SecretManager = Depends(get_secret_manager),
) -> dict[str, Any]:
    """Update system settings & Fernet-encrypt new sensitive credentials at rest."""
    normalized: dict[str, Any] = {}
    if isinstance(payload.get("settings"), dict):
        normalized.update(payload["settings"])
    if isinstance(payload.get("groups"), dict):
        for grp_entries in payload["groups"].values():
            if isinstance(grp_entries, dict):
                normalized.update(grp_entries)
    for k, v in payload.items():
        if k in _WRAPPER_KEYS:
            continue
        normalized[k] = v

    if "SNIPE_POLL_SECONDS" in normalized and normalized["SNIPE_POLL_SECONDS"] is not None:
        try:
            snipe_sec = int(normalized["SNIPE_POLL_SECONDS"])
        except (TypeError, ValueError) as exc:
            raise ApiError(
                422,
                "VALIDATION_ERROR",
                "SNIPE_POLL_SECONDS 必须为整数且不少于 15 秒",
            ) from exc
        if snipe_sec < 15:
            raise ApiError(
                422,
                "VALIDATION_ERROR",
                "SNIPE_POLL_SECONDS 不得低于 15 秒安全下限",
            )

    repo = SystemSettingsRepository(session, secret_manager)
    try:
        grouped = await repo.patch_settings(normalized)
    except ValueError as exc:
        raise ApiError(422, "VALIDATION_ERROR", str(exc)) from exc

    scheduler = get_scheduler(request)
    reload_fn = getattr(scheduler, "reload_settings", None)
    if callable(reload_fn):
        res = reload_fn()
        if hasattr(res, "__await__"):
            await res

    return _format_settings_response(grouped)


@router.post("/notifications/{channel}/test")
async def test_notification_channel(
    channel: str,
    request: Request,
    _admin: str = Depends(require_admin),
    secret_manager: SecretManager = Depends(get_secret_manager),
    event_bus: AsyncEventBus = Depends(get_event_bus),
) -> dict[str, Any]:
    """Send an immediate connectivity test message to `telegram` | `bark` | `webhook`."""
    ch = channel.strip().lower()
    if ch not in {"telegram", "bark", "webhook"}:
        raise ApiError(
            400,
            "INVALID_CHANNEL",
            f"不支持的通知渠道: {channel}（仅支持 telegram / bark / webhook）",
        )

    hub: NotificationHub | None = get_notification_hub(request)
    owns_ephemeral_hub = False
    if hub is None:
        hub = NotificationHub(
            get_db_manager(request),
            secret_manager,
            event_bus=event_bus,
        )
        owns_ephemeral_hub = True

    try:
        return await hub.send_test(ch)
    except NotificationDeliveryError as exc:
        raise ApiError(400, "NOTIFICATION_TEST_FAILED", str(exc)) from exc
    finally:
        if owns_ephemeral_hub:
            await hub.stop()


@router.get("/backup/export")
async def export_rules_backup(
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Export non-sensitive JSON backup of special PIDs, single-PID rules, and value rules."""
    products = await ProductRepository(session).list_products(is_special=True)
    pid_rules = await PidWatchRuleRepository(session).list_rules()
    value_rules = await ValueSnipeRuleRepository(session).list_rules()

    exported_products = [
        {
            "pid": p.pid,
            "name": p.name,
            "is_special": p.is_special,
            "probe_tier": p.probe_tier,
            "region_code": p.region_code,
            "line_tier": p.line_tier,
            "cpu_cores": p.cpu_cores,
            "ram_gb": p.ram_gb,
            "disk_gb": p.disk_gb,
            "traffic_gb": p.traffic_gb,
            "port_gbps": p.port_gbps,
            "raw_specs": p.raw_specs,
            "discovery_source": p.discovery_source,
        }
        for p in products
    ]

    return {
        "schema_version": "1.0",
        "exported_at": int(time.time()),
        "products": exported_products,
        "pid_rules": [r.to_dict() for r in pid_rules],
        "value_rules": [vr.to_dict() for vr in value_rules],
    }


@router.post("/backup/import")
async def import_rules_backup(
    payload: dict[str, Any] = Body(...),
    _admin: str = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Idempotently merge special PIDs, single-PID rules, and value rules without touching encrypted secrets."""
    raw_products = payload.get("products")
    raw_pid_rules = payload.get("pid_rules")
    raw_value_rules = payload.get("value_rules")

    if not any(
        isinstance(section, list)
        for section in (raw_products, raw_pid_rules, raw_value_rules)
    ):
        raise ApiError(
            422,
            "INVALID_BACKUP_FORMAT",
            "备份 JSON 缺少 products / pid_rules / value_rules 数组字段",
        )

    prod_repo = ProductRepository(session)
    pid_rule_repo = PidWatchRuleRepository(session)
    val_rule_repo = ValueSnipeRuleRepository(session)

    imported_products = 0
    if isinstance(raw_products, list):
        for item in raw_products:
            if not isinstance(item, dict) or "pid" not in item:
                continue
            pid = int(item["pid"])
            if pid <= 0:
                continue
            await prod_repo.upsert_product(
                pid,
                name=item.get("name"),
                is_special=bool(item.get("is_special", True)),
                probe_tier=str(item.get("probe_tier") or "watchlist"),
                region_code=item.get("region_code"),
                line_tier=item.get("line_tier"),
                cpu_cores=item.get("cpu_cores"),
                ram_gb=item.get("ram_gb"),
                disk_gb=item.get("disk_gb"),
                traffic_gb=item.get("traffic_gb"),
                port_gbps=item.get("port_gbps"),
                raw_specs=item.get("raw_specs"),
                discovery_source=str(item.get("discovery_source") or "manual"),
            )
            imported_products += 1

    imported_pid_rules = 0
    if isinstance(raw_pid_rules, list):
        for item in raw_pid_rules:
            if not isinstance(item, dict) or "pid" not in item:
                continue
            pid = int(item["pid"])
            if pid <= 0:
                continue
            await pid_rule_repo.upsert_rule(
                pid,
                mode=str(item.get("mode") or "watch_only"),
                status="paused"
                if item.get("status") == "paused"
                else "armed",
                preferred_cycles=item.get("preferred_cycles"),
                max_order_usd=(
                    str(item["max_order_usd"])
                    if item.get("max_order_usd") not in (None, "")
                    else None
                ),
                expected_name=str(item.get("expected_name") or ""),
                payment_policy=str(item.get("payment_policy") or "credit_or_manual"),
                custom_options=item.get("custom_options")
                if isinstance(item.get("custom_options"), dict)
                else {},
                channels=item.get("channels")
                if isinstance(item.get("channels"), list)
                else None,
            )
            imported_pid_rules += 1

    imported_value_rules = 0
    if isinstance(raw_value_rules, list):
        existing_val_rules = await val_rule_repo.list_rules()
        existing_by_name = {r.name: r for r in existing_val_rules}
        for item in raw_value_rules:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            r_name = str(item["name"])
            target_status = "paused" if item.get("status") == "paused" else "armed"
            if r_name in existing_by_name:
                await val_rule_repo.update_rule(
                    existing_by_name[r_name].id,
                    preset_code=str(item.get("preset_code") or ""),
                    scope=str(item.get("scope") or "special_and_new"),
                    action=str(item.get("action") or "notify_only"),
                    status=target_status,
                    regions=item.get("regions") or [],
                    tiers=item.get("tiers") or [],
                    include_keyword=str(item.get("include_keyword") or ""),
                    exclude_keyword=str(item.get("exclude_keyword") or ""),
                    min_cpu=float(item.get("min_cpu") or 0.0),
                    min_ram_gb=float(item.get("min_ram_gb") or 0.0),
                    min_disk_gb=float(item.get("min_disk_gb") or 0.0),
                    min_traffic_gb=float(item.get("min_traffic_gb") or 0.0),
                    min_value_score=int(item.get("min_value_score") or 0),
                    max_annual_usd=(
                        str(item["max_annual_usd"])
                        if item.get("max_annual_usd") not in (None, "")
                        else None
                    ),
                    max_order_usd=(
                        str(item["max_order_usd"])
                        if item.get("max_order_usd") not in (None, "")
                        else None
                    ),
                    preferred_cycles=item.get("preferred_cycles")
                    or ["annually", "biennially", "semiannually", "quarterly"],
                    payment_policy=str(item.get("payment_policy") or "credit_or_manual"),
                    max_orders=max(1, int(item.get("max_orders") or 1)),
                    channels=item.get("channels") or ["telegram", "bark", "webhook"],
                )
            else:
                created = await val_rule_repo.create_rule(
                    name=r_name,
                    preset_code=str(item.get("preset_code") or ""),
                    scope=str(item.get("scope") or "special_and_new"),
                    action=str(item.get("action") or "notify_only"),
                    status=target_status,
                    regions=item.get("regions") or [],
                    tiers=item.get("tiers") or [],
                    include_keyword=str(item.get("include_keyword") or ""),
                    exclude_keyword=str(item.get("exclude_keyword") or ""),
                    min_cpu=float(item.get("min_cpu") or 0.0),
                    min_ram_gb=float(item.get("min_ram_gb") or 0.0),
                    min_disk_gb=float(item.get("min_disk_gb") or 0.0),
                    min_traffic_gb=float(item.get("min_traffic_gb") or 0.0),
                    min_value_score=int(item.get("min_value_score") or 0),
                    max_annual_usd=(
                        str(item["max_annual_usd"])
                        if item.get("max_annual_usd") not in (None, "")
                        else None
                    ),
                    max_order_usd=(
                        str(item["max_order_usd"])
                        if item.get("max_order_usd") not in (None, "")
                        else None
                    ),
                    preferred_cycles=item.get("preferred_cycles"),
                    payment_policy=str(item.get("payment_policy") or "credit_or_manual"),
                    max_orders=max(1, int(item.get("max_orders") or 1)),
                    channels=item.get("channels"),
                )
                existing_by_name[r_name] = created
            imported_value_rules += 1

    return {
        "ok": True,
        "imported": {
            "products": imported_products,
            "pid_rules": imported_pid_rules,
            "value_rules": imported_value_rules,
        },
    }
