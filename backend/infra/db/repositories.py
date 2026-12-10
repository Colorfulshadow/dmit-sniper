"""Async repositories for all 9 SQLite tables with masked secret reads & optimistic locks."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
import json
import time
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Select, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.core.security import SECRET_MASK, SecretManager, hash_password, mask_secret
from backend.infra.db.models import (
    ACTIVE_ORDER_STATUSES,
    BrowserSessionStateModel,
    EventModel,
    NotificationDeliveryModel,
    OrderModel,
    PidFrontierStateModel,
    PidWatchRuleModel,
    ProductModel,
    SystemSettingModel,
    ValueSnipeRuleModel,
)
from backend.infra.db.seed import INTERNAL_HIDDEN_SETTING_KEYS, SENSITIVE_SETTING_KEYS


class RepositoryConflictError(Exception):
    """Raised on optimistic lock version mismatch or duplicate active order/idempotency key."""


class DuplicateActiveOrderError(RepositoryConflictError):
    """Raised when attempting to enqueue a second active order for the same PID."""


class OptimisticLockError(RepositoryConflictError):
    """Raised when expected_version does not match current DB row version."""


def _now_ts() -> int:
    return int(time.time())


def _dump_json(val: Any) -> str:
    if isinstance(val, str):
        return val
    return json.dumps(val, ensure_ascii=False)


class ProductRepository:
    """Async repository for `products`."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_pid(self, pid: int) -> ProductModel | None:
        stmt = (
            select(ProductModel)
            .options(selectinload(ProductModel.pid_rule))
            .where(ProductModel.pid == pid)
        )
        return await self.session.scalar(stmt)

    async def list_products(
        self,
        *,
        is_special: bool | None = None,
        stock_status: str | None = None,
        region_code: str | None = None,
        line_tier: str | None = None,
        min_score: int | None = None,
        probe_tier: str | None = None,
        q: str | None = None,
    ) -> list[ProductModel]:
        stmt: Select[tuple[ProductModel]] = select(ProductModel).options(
            selectinload(ProductModel.pid_rule)
        )
        if is_special is not None:
            stmt = stmt.where(ProductModel.is_special.is_(is_special))
        if stock_status:
            stmt = stmt.where(ProductModel.stock_status == stock_status)
        if region_code:
            stmt = stmt.where(ProductModel.region_code == region_code.upper())
        if line_tier:
            stmt = stmt.where(ProductModel.line_tier == line_tier.lower())
        if min_score is not None:
            stmt = stmt.where(ProductModel.value_score >= min_score)
        if probe_tier:
            stmt = stmt.where(ProductModel.probe_tier == probe_tier)
        if q and q.strip():
            token = q.strip()
            clauses = [
                ProductModel.name.ilike(f"%{token}%"),
                ProductModel.raw_specs.ilike(f"%{token}%"),
            ]
            if token.isdigit():
                clauses.append(ProductModel.pid == int(token))
            stmt = stmt.where(or_(*clauses))

        stmt = stmt.order_by(
            ProductModel.is_special.desc(),
            ProductModel.value_score.desc(),
            ProductModel.pid.asc(),
        )
        return list((await self.session.scalars(stmt)).all())

    async def upsert_product(
        self,
        pid: int,
        *,
        name: str | None = None,
        is_special: bool | None = None,
        probe_tier: str | None = None,
        stock_status: str | None = None,
        region_code: str | None = None,
        line_tier: str | None = None,
        cpu_cores: float | None = None,
        ram_gb: float | None = None,
        disk_gb: float | None = None,
        traffic_gb: float | None = None,
        port_gbps: float | None = None,
        raw_specs: str | None = None,
        cycles: dict[str, Any] | str | None = None,
        options: dict[str, Any] | str | None = None,
        min_annual_usd: float | None = None,
        best_cycle: str | None = None,
        value_score: int | None = None,
        value_grade: str | None = None,
        discovery_source: str = "manual",
        last_probed_at: int | None = None,
        last_probe_ms: int | None = None,
        last_in_stock_at: int | None = None,
    ) -> ProductModel:
        now = _now_ts()
        product = await self.get_by_pid(pid)
        if product is None:
            product = ProductModel(
                pid=pid,
                name=name or f"DMIT PID {pid}",
                is_special=bool(is_special) if is_special is not None else True,
                probe_tier=probe_tier or "watchlist",
                stock_status=stock_status or "unknown",
                region_code=region_code or "OTHER",
                line_tier=line_tier or "other",
                cpu_cores=cpu_cores or 0.0,
                ram_gb=ram_gb or 0.0,
                disk_gb=disk_gb or 0.0,
                traffic_gb=traffic_gb or 0.0,
                port_gbps=port_gbps or 0.0,
                raw_specs=raw_specs or "",
                cycles_json=_dump_json(cycles) if cycles is not None else "{}",
                options_json=_dump_json(options) if options is not None else "{}",
                min_annual_usd=min_annual_usd,
                best_cycle=best_cycle,
                value_score=value_score or 0,
                value_grade=value_grade or "-",
                discovery_source=discovery_source,
                first_seen_at=now,
                last_probed_at=last_probed_at,
                last_probe_ms=last_probe_ms,
                last_in_stock_at=last_in_stock_at,
            )
            self.session.add(product)
        else:
            if name:
                product.name = name
            if is_special is not None:
                product.is_special = is_special
            if probe_tier is not None:
                product.probe_tier = probe_tier
            if stock_status is not None:
                product.stock_status = stock_status
            if region_code is not None:
                product.region_code = region_code
            if line_tier is not None:
                product.line_tier = line_tier
            if cpu_cores is not None:
                product.cpu_cores = cpu_cores
            if ram_gb is not None:
                product.ram_gb = ram_gb
            if disk_gb is not None:
                product.disk_gb = disk_gb
            if traffic_gb is not None:
                product.traffic_gb = traffic_gb
            if port_gbps is not None:
                product.port_gbps = port_gbps
            if raw_specs is not None:
                product.raw_specs = raw_specs
            if cycles is not None:
                product.cycles_json = _dump_json(cycles)
            if options is not None:
                product.options_json = _dump_json(options)
            if min_annual_usd is not None:
                product.min_annual_usd = min_annual_usd
            if best_cycle is not None:
                product.best_cycle = best_cycle
            if value_score is not None:
                product.value_score = value_score
            if value_grade is not None:
                product.value_grade = value_grade
            if last_probed_at is not None:
                product.last_probed_at = last_probed_at
            if last_probe_ms is not None:
                product.last_probe_ms = last_probe_ms
            if last_in_stock_at is not None:
                product.last_in_stock_at = last_in_stock_at

        await self.session.flush()
        return product

    async def batch_add_pids(
        self,
        pids: Sequence[int],
        *,
        is_special: bool = True,
        probe_tier: str = "watchlist",
        discovery_source: str = "manual",
    ) -> list[ProductModel]:
        added_or_updated: list[ProductModel] = []
        for raw_pid in pids:
            pid = int(raw_pid)
            if pid <= 0:
                continue
            item = await self.upsert_product(
                pid,
                is_special=is_special,
                probe_tier=probe_tier,
                discovery_source=discovery_source,
            )
            added_or_updated.append(item)
        return added_or_updated

    async def delete_product(self, pid: int) -> bool:
        product = await self.get_by_pid(pid)
        if product is None:
            return False
        await self.session.delete(product)
        await self.session.flush()
        return True


class PidWatchRuleRepository:
    """Async repository for `pid_watch_rules`."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, rule_id: int) -> PidWatchRuleModel | None:
        return await self.session.get(PidWatchRuleModel, rule_id)

    async def get_by_pid(self, pid: int) -> PidWatchRuleModel | None:
        stmt = select(PidWatchRuleModel).where(PidWatchRuleModel.pid == pid)
        return await self.session.scalar(stmt)

    async def list_rules(
        self,
        *,
        status: str | None = None,
        mode: str | None = None,
    ) -> list[PidWatchRuleModel]:
        stmt = select(PidWatchRuleModel)
        if status:
            stmt = stmt.where(PidWatchRuleModel.status == status)
        if mode:
            stmt = stmt.where(PidWatchRuleModel.mode == mode)
        stmt = stmt.order_by(PidWatchRuleModel.updated_at.desc(), PidWatchRuleModel.id.asc())
        return list((await self.session.scalars(stmt)).all())

    async def upsert_rule(
        self,
        pid: int,
        *,
        mode: str = "watch_only",
        status: str = "armed",
        preferred_cycles: Sequence[str] | None = None,
        max_order_usd: str | None = None,
        expected_name: str = "",
        payment_policy: str = "credit_or_manual",
        custom_options: dict[str, Any] | None = None,
        channels: Sequence[str] | None = None,
        expected_version: int | None = None,
    ) -> PidWatchRuleModel:
        now = _now_ts()
        # Ensure parent product row exists for FK integrity
        product = await self.session.get(ProductModel, pid)
        if product is None:
            self.session.add(
                ProductModel(
                    pid=pid,
                    name=expected_name or f"DMIT PID {pid}",
                    is_special=True,
                    probe_tier="snipe" if mode in {"auto_buy", "dry_run"} else "watchlist",
                    stock_status="unknown",
                    discovery_source="manual",
                    first_seen_at=now,
                )
            )
            await self.session.flush()

        rule = await self.get_by_pid(pid)
        cycles_list = (
            list(preferred_cycles)
            if preferred_cycles is not None
            else ["annually", "biennially", "semiannually", "quarterly"]
        )
        channels_list = (
            list(channels)
            if channels is not None
            else ["telegram", "bark", "webhook"]
        )

        if rule is None:
            rule = PidWatchRuleModel(
                pid=pid,
                mode=mode,
                status=status,
                preferred_cycles_json=_dump_json(cycles_list),
                max_order_usd=max_order_usd,
                expected_name=expected_name,
                payment_policy=payment_policy,
                custom_options_json=_dump_json(custom_options or {}),
                channels_json=_dump_json(channels_list),
                version=1,
                updated_at=now,
            )
            self.session.add(rule)
        else:
            if expected_version is not None and rule.version != expected_version:
                raise OptimisticLockError(
                    f"PID rule {rule.id} version conflict: expected {expected_version}, got {rule.version}"
                )
            rule.mode = mode
            rule.status = status
            if preferred_cycles is not None:
                rule.preferred_cycles_json = _dump_json(cycles_list)
            rule.max_order_usd = max_order_usd
            rule.expected_name = expected_name
            rule.payment_policy = payment_policy
            if custom_options is not None:
                rule.custom_options_json = _dump_json(custom_options)
            if channels is not None:
                rule.channels_json = _dump_json(channels_list)
            rule.version += 1
            rule.updated_at = now

        await self.session.flush()
        return rule

    async def update_rule(
        self,
        rule_id: int,
        *,
        expected_version: int | None = None,
        **updates: Any,
    ) -> PidWatchRuleModel | None:
        rule = await self.get_by_id(rule_id)
        if rule is None:
            return None
        if expected_version is not None and rule.version != expected_version:
            raise OptimisticLockError(
                f"PID rule {rule.id} version conflict: expected {expected_version}, got {rule.version}"
            )
        json_field_map = {
            "preferred_cycles": "preferred_cycles_json",
            "custom_options": "custom_options_json",
            "channels": "channels_json",
        }
        for key, value in updates.items():
            if key in json_field_map and value is not None:
                setattr(rule, json_field_map[key], _dump_json(value))
            elif hasattr(rule, key) and key not in {"id", "pid", "version"}:
                setattr(rule, key, value)
        rule.version += 1
        rule.updated_at = _now_ts()
        await self.session.flush()
        return rule

    async def delete_rule(self, rule_id: int) -> bool:
        rule = await self.get_by_id(rule_id)
        if rule is None:
            return False
        await self.session.delete(rule)
        await self.session.flush()
        return True

    async def delete_by_pid(self, pid: int) -> bool:
        res = await self.session.execute(
            delete(PidWatchRuleModel).where(PidWatchRuleModel.pid == pid)
        )
        await self.session.flush()
        return (res.rowcount or 0) > 0


class ValueSnipeRuleRepository:
    """Async repository for `value_snipe_rules`."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, rule_id: int) -> ValueSnipeRuleModel | None:
        return await self.session.get(ValueSnipeRuleModel, rule_id)

    async def list_rules(
        self,
        *,
        status: str | None = None,
    ) -> list[ValueSnipeRuleModel]:
        stmt = select(ValueSnipeRuleModel)
        if status:
            stmt = stmt.where(ValueSnipeRuleModel.status == status)
        stmt = stmt.order_by(ValueSnipeRuleModel.updated_at.desc(), ValueSnipeRuleModel.id.asc())
        return list((await self.session.scalars(stmt)).all())

    async def create_rule(
        self,
        *,
        name: str,
        preset_code: str = "",
        scope: str = "special_and_new",
        action: str = "notify_only",
        status: str = "armed",
        regions: Sequence[str] = (),
        tiers: Sequence[str] = (),
        include_keyword: str = "",
        exclude_keyword: str = "",
        min_cpu: float = 0.0,
        min_ram_gb: float = 0.0,
        min_disk_gb: float = 0.0,
        min_traffic_gb: float = 0.0,
        min_value_score: int = 0,
        max_annual_usd: str | None = None,
        max_order_usd: str | None = None,
        preferred_cycles: Sequence[str] | None = None,
        payment_policy: str = "credit_or_manual",
        max_orders: int = 1,
        armed_since_seq: int = 0,
        channels: Sequence[str] | None = None,
    ) -> ValueSnipeRuleModel:
        cycles_list = (
            list(preferred_cycles)
            if preferred_cycles is not None
            else ["annually", "biennially", "semiannually", "quarterly"]
        )
        channels_list = (
            list(channels)
            if channels is not None
            else ["telegram", "bark", "webhook"]
        )
        rule = ValueSnipeRuleModel(
            name=name,
            preset_code=preset_code,
            scope=scope,
            action=action,
            status=status,
            regions_json=_dump_json(list(regions)),
            tiers_json=_dump_json(list(tiers)),
            include_keyword=include_keyword,
            exclude_keyword=exclude_keyword,
            min_cpu=min_cpu,
            min_ram_gb=min_ram_gb,
            min_disk_gb=min_disk_gb,
            min_traffic_gb=min_traffic_gb,
            min_value_score=min_value_score,
            max_annual_usd=max_annual_usd,
            max_order_usd=max_order_usd,
            preferred_cycles_json=_dump_json(cycles_list),
            payment_policy=payment_policy,
            max_orders=max(1, int(max_orders)),
            matched_orders_count=0,
            armed_since_seq=armed_since_seq,
            channels_json=_dump_json(channels_list),
            last_eval_note="",
            version=1,
            updated_at=_now_ts(),
        )
        self.session.add(rule)
        await self.session.flush()
        return rule

    async def update_rule(
        self,
        rule_id: int,
        *,
        expected_version: int | None = None,
        **updates: Any,
    ) -> ValueSnipeRuleModel | None:
        rule = await self.get_by_id(rule_id)
        if rule is None:
            return None
        if expected_version is not None and rule.version != expected_version:
            raise OptimisticLockError(
                f"Value rule {rule.id} version conflict: expected {expected_version}, got {rule.version}"
            )
        json_field_map = {
            "regions": "regions_json",
            "tiers": "tiers_json",
            "preferred_cycles": "preferred_cycles_json",
            "channels": "channels_json",
        }
        for key, value in updates.items():
            if key in json_field_map and value is not None:
                setattr(rule, json_field_map[key], _dump_json(value))
            elif hasattr(rule, key) and key not in {"id", "version"}:
                setattr(rule, key, value)
        rule.version += 1
        rule.updated_at = _now_ts()
        await self.session.flush()
        return rule

    async def increment_matched_orders(self, rule_id: int) -> ValueSnipeRuleModel | None:
        rule = await self.get_by_id(rule_id)
        if rule is None:
            return None
        rule.matched_orders_count += 1
        if rule.matched_orders_count >= rule.max_orders:
            rule.status = "matched"
        rule.version += 1
        rule.updated_at = _now_ts()
        await self.session.flush()
        return rule

    async def delete_rule(self, rule_id: int) -> bool:
        rule = await self.get_by_id(rule_id)
        if rule is None:
            return False
        await self.session.delete(rule)
        await self.session.flush()
        return True


class OrderRepository:
    """Async repository for `orders` enforcing active-PID uniqueness & 24h circuit breaker."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, order_id: int) -> OrderModel | None:
        return await self.session.get(OrderModel, order_id)

    async def get_by_idempotency_key(self, idempotency_key: str) -> OrderModel | None:
        stmt = select(OrderModel).where(OrderModel.idempotency_key == idempotency_key)
        return await self.session.scalar(stmt)

    async def has_active_order_for_pid(self, pid: int) -> bool:
        stmt = (
            select(func.count())
            .select_from(OrderModel)
            .where(
                OrderModel.pid == pid,
                OrderModel.status.in_(ACTIVE_ORDER_STATUSES),
            )
        )
        count = await self.session.scalar(stmt)
        return bool(count and count > 0)

    async def count_recent_auto_orders(
        self,
        *,
        window_seconds: int = 86400,
        now: int | None = None,
    ) -> int:
        """Count auto_buy orders in ('submitting','completed','needs_review') within 24h."""
        cutoff = (_now_ts() if now is None else now) - window_seconds
        stmt = (
            select(func.count())
            .select_from(OrderModel)
            .where(
                OrderModel.mode == "auto_buy",
                OrderModel.status.in_(("submitting", "completed", "needs_review")),
                OrderModel.created_at > cutoff,
            )
        )
        return int((await self.session.scalar(stmt)) or 0)

    async def list_orders(
        self,
        *,
        pid: int | None = None,
        status: str | None = None,
        mode: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[OrderModel], int]:
        filters = []
        if pid is not None:
            filters.append(OrderModel.pid == pid)
        if status:
            filters.append(OrderModel.status == status)
        if mode:
            filters.append(OrderModel.mode == mode)

        count_stmt = select(func.count()).select_from(OrderModel)
        if filters:
            count_stmt = count_stmt.where(*filters)
        total = int((await self.session.scalar(count_stmt)) or 0)

        stmt = select(OrderModel)
        if filters:
            stmt = stmt.where(*filters)
        stmt = (
            stmt.order_by(OrderModel.created_at.desc(), OrderModel.id.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list((await self.session.scalars(stmt)).all())
        return items, total

    async def create_order(
        self,
        *,
        idempotency_key: str,
        pid: int,
        trigger_source: str,
        mode: str = "dry_run",
        status: str = "queued",
        product_name: str = "",
        trigger_rule_id: int | None = None,
        billing_cycle: str = "",
        total_due_usd: str = "0.00",
        payment_used: str = "none",
        gateway_code: str = "",
        created_at: int | None = None,
    ) -> OrderModel:
        if status in ACTIVE_ORDER_STATUSES and await self.has_active_order_for_pid(pid):
            raise DuplicateActiveOrderError(
                f"Active order already exists for PID {pid}"
            )
        order = OrderModel(
            idempotency_key=idempotency_key,
            pid=pid,
            product_name=product_name,
            trigger_source=trigger_source,
            trigger_rule_id=trigger_rule_id,
            mode=mode,
            status=status,
            billing_cycle=billing_cycle,
            total_due_usd=total_due_usd,
            payment_used=payment_used,
            gateway_code=gateway_code,
            created_at=_now_ts() if created_at is None else created_at,
        )
        try:
            async with self.session.begin_nested():
                self.session.add(order)
                await self.session.flush()
        except IntegrityError as exc:
            raise DuplicateActiveOrderError(
                f"Duplicate active order or idempotency_key for PID {pid}: {idempotency_key}"
            ) from exc
        return order

    async def update_order_status(
        self,
        order_id: int,
        status: str,
        **fields: Any,
    ) -> OrderModel | None:
        order = await self.get_by_id(order_id)
        if order is None:
            return None
        order.status = status
        for k, v in fields.items():
            if hasattr(order, k) and k not in {"id", "idempotency_key"}:
                setattr(order, k, v)
        if status in {"completed", "failed", "needs_review"} and order.finished_at is None:
            order.finished_at = _now_ts()
        await self.session.flush()
        return order

    async def recover_interrupted_orders(self) -> list[OrderModel]:
        """Transition interrupted verifying/submitting orders on startup to needs_review."""
        stmt = select(OrderModel).where(
            OrderModel.status.in_(("verifying", "submitting"))
        )
        interrupted = list((await self.session.scalars(stmt)).all())
        now = _now_ts()
        for order in interrupted:
            prev_status = order.status
            order.status = "needs_review"
            order.finished_at = now
            if not order.error_detail:
                order.error_detail = (
                    f"服务在 {prev_status} 阶段重启或中断，为防止重复扣款已挂起待人工核对"
                )
        if interrupted:
            await self.session.flush()
        return interrupted


class EventRepository:
    """Async repository for `events`."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_event(
        self,
        *,
        kind: str,
        title: str,
        message: str = "",
        severity: str = "info",
        pid: int | None = None,
        order_id: int | None = None,
        action_url: str = "",
        channels: Sequence[str] = (),
        ts: int | None = None,
    ) -> EventModel:
        evt = EventModel(
            ts=_now_ts() if ts is None else ts,
            kind=kind,
            severity=severity,
            pid=pid,
            order_id=order_id,
            title=title,
            message=message,
            action_url=action_url,
            deliveries=[],
        )
        self.session.add(evt)
        await self.session.flush()

        for ch in dict.fromkeys(channels):
            evt.deliveries.append(
                NotificationDeliveryModel(
                    event_id=evt.id,
                    channel=ch,
                    status="pending",
                    attempts=0,
                    next_retry_at=evt.ts,
                )
            )
        if channels:
            await self.session.flush()
        return evt

    async def list_events(
        self,
        *,
        kind: str | None = None,
        severity: str | None = None,
        pid: str | int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[EventModel]:
        stmt = select(EventModel).options(selectinload(EventModel.deliveries))
        if kind:
            stmt = stmt.where(EventModel.kind == kind)
        if severity:
            stmt = stmt.where(EventModel.severity == severity)
        if pid is not None:
            stmt = stmt.where(EventModel.pid == pid)
        stmt = (
            stmt.order_by(EventModel.ts.desc(), EventModel.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list((await self.session.scalars(stmt)).all())


class NotificationDeliveryRepository:
    """Async repository for `notification_deliveries`."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def enqueue_deliveries(
        self,
        event_id: int,
        channels: Sequence[str],
    ) -> list[NotificationDeliveryModel]:
        now = _now_ts()
        created: list[NotificationDeliveryModel] = []
        for ch in dict.fromkeys(channels):
            row = NotificationDeliveryModel(
                event_id=event_id,
                channel=ch,
                status="pending",
                attempts=0,
                next_retry_at=now,
            )
            self.session.add(row)
            created.append(row)
        if created:
            await self.session.flush()
        return created

    async def list_due_deliveries(
        self,
        *,
        now: int | None = None,
        limit: int = 20,
    ) -> list[NotificationDeliveryModel]:
        current = _now_ts() if now is None else now
        stmt = (
            select(NotificationDeliveryModel)
            .where(
                NotificationDeliveryModel.status == "pending",
                or_(
                    NotificationDeliveryModel.next_retry_at.is_(None),
                    NotificationDeliveryModel.next_retry_at <= current,
                ),
            )
            .order_by(NotificationDeliveryModel.id.asc())
            .limit(limit)
        )
        return list((await self.session.scalars(stmt)).all())

    async def mark_sending(self, delivery_id: int) -> NotificationDeliveryModel | None:
        row = await self.session.get(NotificationDeliveryModel, delivery_id)
        if row is None:
            return None
        row.status = "sending"
        await self.session.flush()
        return row

    async def mark_sent(self, delivery_id: int) -> NotificationDeliveryModel | None:
        row = await self.session.get(NotificationDeliveryModel, delivery_id)
        if row is None:
            return None
        row.attempts += 1
        row.status = "sent"
        row.next_retry_at = None
        row.error_summary = ""
        await self.session.flush()
        return row

    async def mark_failed_or_retry(
        self,
        delivery_id: int,
        error_summary: str,
        *,
        max_attempts: int = 5,
        base_delay_s: int = 5,
        now: int | None = None,
    ) -> NotificationDeliveryModel | None:
        row = await self.session.get(NotificationDeliveryModel, delivery_id)
        if row is None:
            return None
        row.attempts += 1
        row.error_summary = error_summary[:500]
        if row.attempts >= max_attempts:
            row.status = "failed"
            row.next_retry_at = None
        else:
            current = _now_ts() if now is None else now
            backoff = base_delay_s * (2 ** (row.attempts - 1))
            row.status = "pending"
            row.next_retry_at = current + backoff
        await self.session.flush()
        return row


class FrontierStateRepository:
    """Async repository for singleton `pid_frontier_state` (id=1)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_state(self) -> PidFrontierStateModel:
        state = await self.session.get(PidFrontierStateModel, 1)
        if state is None:
            state = PidFrontierStateModel(
                id=1,
                max_known_valid_pid=218,
                frontier_window_size=15,
                cursor_pid=219,
                probed_empty_pids_json="{}",
                seen_announcements_json="{}",
                updated_at=_now_ts(),
            )
            self.session.add(state)
            await self.session.flush()
        return state

    async def update_state(self, **fields: Any) -> PidFrontierStateModel:
        state = await self.get_state()
        for k, v in fields.items():
            if k == "probed_empty_pids" and isinstance(v, dict):
                state.probed_empty_pids_json = _dump_json(v)
            elif k == "seen_announcements" and isinstance(v, dict):
                state.seen_announcements_json = _dump_json(v)
            elif hasattr(state, k) and k != "id":
                setattr(state, k, v)
        state.updated_at = _now_ts()
        await self.session.flush()
        return state

    async def record_valid_pid(self, pid: int) -> PidFrontierStateModel:
        state = await self.get_state()
        probed_empty = json.loads(state.probed_empty_pids_json or "{}")
        probed_empty.pop(str(pid), None)
        state.probed_empty_pids_json = _dump_json(probed_empty)
        if pid > state.max_known_valid_pid:
            state.max_known_valid_pid = pid
            if state.cursor_pid <= pid:
                state.cursor_pid = pid + 1
        state.updated_at = _now_ts()
        await self.session.flush()
        return state

    async def record_empty_pid_probe(
        self,
        pid: int,
        probed_at: int | None = None,
    ) -> PidFrontierStateModel:
        state = await self.get_state()
        ts = _now_ts() if probed_at is None else probed_at
        probed_empty = json.loads(state.probed_empty_pids_json or "{}")
        probed_empty[str(pid)] = ts
        state.probed_empty_pids_json = _dump_json(probed_empty)
        state.last_frontier_scan_at = ts
        state.updated_at = ts
        await self.session.flush()
        return state

    async def is_announcement_seen(self, key: str, content_hash: str) -> bool:
        state = await self.get_state()
        seen = json.loads(state.seen_announcements_json or "{}")
        return seen.get(key) == content_hash

    async def mark_announcement_seen(
        self,
        key: str,
        content_hash: str,
    ) -> PidFrontierStateModel:
        state = await self.get_state()
        now = _now_ts()
        seen = json.loads(state.seen_announcements_json or "{}")
        seen[key] = content_hash
        state.seen_announcements_json = _dump_json(seen)
        state.last_announcement_poll_at = now
        state.updated_at = now
        await self.session.flush()
        return state


class BrowserSessionRepository:
    """Async repository for singleton `browser_session_state` (id=1)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_state(self) -> BrowserSessionStateModel:
        state = await self.session.get(BrowserSessionStateModel, 1)
        if state is None:
            state = BrowserSessionStateModel(
                id=1,
                health_status="unconfigured",
                updated_at=_now_ts(),
            )
            self.session.add(state)
            await self.session.flush()
        return state

    async def update_state(self, **fields: Any) -> BrowserSessionStateModel:
        state = await self.get_state()
        for k, v in fields.items():
            if k == "available_gateways" and isinstance(v, list):
                state.available_gateways_json = _dump_json(v)
            elif hasattr(state, k) and k != "id":
                setattr(state, k, v)
        state.updated_at = _now_ts()
        await self.session.flush()
        return state


class SystemSettingsRepository:
    """Async repository for `system_settings` with Fernet encryption & zero-leak masked reads."""

    SENSITIVE_KEYS = SENSITIVE_SETTING_KEYS
    INTERNAL_HIDDEN_KEYS = INTERNAL_HIDDEN_SETTING_KEYS

    DEFAULT_KEY_GROUPS: dict[str, str] = {
        "SCHEDULER_PAUSED": "scheduler",
        "SNIPE_POLL_SECONDS": "scheduler",
        "WATCHLIST_POLL_SECONDS": "scheduler",
        "ANNOUNCEMENT_POLL_SECONDS": "scheduler",
        "CATALOG_POLL_SECONDS": "scheduler",
        "ENABLE_FRONTIER_EXPLORER": "scheduler",
        "FRONTIER_WINDOW_SIZE": "scheduler",
        "ENABLE_LIVE_ORDERS": "checkout",
        "DEFAULT_PAYMENT_GATEWAY": "checkout",
        "AUTO_CLEAR_CART": "checkout",
        "GLOBAL_DAILY_ORDER_LIMIT": "checkout",
        "DMIT_PROXY_URL": "browser",
        "LINUX_ENABLE_XVFB": "browser",
        "LINUX_ENABLE_NOVNC": "browser",
        "TELEGRAM_BOT_TOKEN": "notifications",
        "TELEGRAM_CHAT_ID": "notifications",
        "TELEGRAM_THREAD_ID": "notifications",
        "TELEGRAM_ENABLE_COMMANDS": "notifications",
        "TELEGRAM_ALLOWED_IDS": "notifications",
        "BARK_URL": "notifications",
        "BARK_LEVEL": "notifications",
        "WEBHOOK_URL": "notifications",
        "WEBHOOK_FORMAT": "notifications",
        "NTFY_TOKEN": "notifications",
        "INBOUND_WEBHOOK_TOKEN": "notifications",
    }

    def __init__(
        self,
        session: AsyncSession,
        secret_manager: SecretManager,
    ) -> None:
        self.session = session
        self.secret_manager = secret_manager

    async def get_raw(self, key: str) -> SystemSettingModel | None:
        return await self.session.get(SystemSettingModel, key)

    async def get_value(self, key: str, default: str = "") -> str:
        """Internal backend read: transparently decrypts encrypted settings."""
        row = await self.get_raw(key)
        if row is None or row.value_text == "":
            return default
        if row.is_encrypted:
            return self.secret_manager.decrypt(row.value_text)
        return row.value_text

    async def get_bool(self, key: str, default: bool = False) -> bool:
        val = (await self.get_value(key, "")).strip().lower()
        if not val:
            return default
        return val in {"1", "true", "yes", "on"}

    async def get_int(self, key: str, default: int = 0) -> int:
        val = (await self.get_value(key, "")).strip()
        if not val:
            return default
        try:
            return int(val)
        except ValueError:
            return default

    async def set_value(
        self,
        key: str,
        value: str,
        *,
        group_name: str | None = None,
        is_encrypted: bool | None = None,
        expected_version: int | None = None,
    ) -> SystemSettingModel:
        if key == "SNIPE_POLL_SECONDS":
            if int(value) < 15:
                raise ValueError("SNIPE_POLL_SECONDS must be >= 15")

        should_encrypt = (
            is_encrypted
            if is_encrypted is not None
            else (key in self.SENSITIVE_KEYS or key == "feed_token")
        )
        stored_text = (
            self.secret_manager.encrypt(value) if (should_encrypt and value) else value
        )
        now = _now_ts()
        row = await self.get_raw(key)
        if row is None:
            resolved_group = group_name or self.DEFAULT_KEY_GROUPS.get(key, "general")
            row = SystemSettingModel(
                key=key,
                group_name=resolved_group,
                value_text=stored_text,
                is_encrypted=should_encrypt,
                version=1,
                updated_at=now,
            )
            self.session.add(row)
        else:
            if expected_version is not None and row.version != expected_version:
                raise OptimisticLockError(
                    f"Setting {key} version conflict: expected {expected_version}, got {row.version}"
                )
            if group_name is not None:
                row.group_name = group_name
            row.value_text = stored_text
            row.is_encrypted = should_encrypt
            row.version += 1
            row.updated_at = now

        await self.session.flush()
        return row

    async def get_grouped_settings(self) -> dict[str, list[dict[str, Any]]]:
        """Public UI grouped settings read: masks secrets and attaches is_configured."""
        stmt = select(SystemSettingModel).order_by(
            SystemSettingModel.group_name.asc(),
            SystemSettingModel.key.asc(),
        )
        rows = (await self.session.scalars(stmt)).all()
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)

        for row in rows:
            if row.key in self.INTERNAL_HIDDEN_KEYS or row.group_name == "auth":
                continue
            is_secret = row.is_encrypted or row.key in self.SENSITIVE_KEYS
            is_configured = bool(row.value_text)
            display_value = (
                mask_secret(row.value_text) if is_secret else row.value_text
            )
            grouped[row.group_name].append(
                {
                    "key": row.key,
                    "group_name": row.group_name,
                    "value": display_value,
                    "is_encrypted": is_secret,
                    "is_configured": is_configured,
                    "version": row.version,
                    "updated_at": row.updated_at,
                }
            )
        return dict(grouped)

    async def patch_settings(
        self,
        updates: dict[str, Any],
    ) -> dict[str, list[dict[str, Any]]]:
        """Apply flat or group-nested setting updates while preserving unedited masked secrets."""
        flat_updates: dict[str, Any] = {}
        for k, v in updates.items():
            if isinstance(v, dict) and k not in self.DEFAULT_KEY_GROUPS:
                for inner_k, inner_v in v.items():
                    flat_updates[inner_k] = inner_v
            else:
                flat_updates[k] = v

        cleaned_updates: dict[str, str] = {}
        for key, raw_val in flat_updates.items():
            if key in self.INTERNAL_HIDDEN_KEYS:
                continue
            if raw_val is None:
                continue
            str_val = (
                ("true" if raw_val else "false")
                if isinstance(raw_val, bool)
                else str(raw_val)
            )
            if key in self.SENSITIVE_KEYS:
                str_val = str_val.strip()
                if str_val == SECRET_MASK or "••••" in str_val:
                    # Frontend sent untouched mask placeholder; preserve existing ciphertext
                    continue
                if (
                    key == "NTFY_TOKEN"
                    and len(str_val) >= 2
                    and str_val[0] == str_val[-1]
                    and str_val[0] in {'"', "'"}
                ):
                    str_val = str_val[1:-1].strip()
            elif key == "WEBHOOK_FORMAT":
                str_val = str_val.strip().lower()
                if str_val and str_val not in {"json", "ntfy"}:
                    raise ValueError("WEBHOOK_FORMAT 仅支持 json 或 ntfy")
            cleaned_updates[key] = str_val

        if "WEBHOOK_URL" in cleaned_updates or "WEBHOOK_FORMAT" in cleaned_updates:
            effective_format = (
                cleaned_updates["WEBHOOK_FORMAT"]
                if "WEBHOOK_FORMAT" in cleaned_updates
                else (await self.get_value("WEBHOOK_FORMAT", "json")).strip().lower()
            ) or "json"
            effective_url = (
                cleaned_updates["WEBHOOK_URL"]
                if "WEBHOOK_URL" in cleaned_updates
                else (await self.get_value("WEBHOOK_URL", "")).strip()
            )
            if effective_url:
                parsed = urlsplit(effective_url)
                if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                    raise ValueError(
                        "WEBHOOK_URL 格式无效，请填写完整的 http:// 或 https:// 地址"
                    )
                host = (parsed.hostname or "").lower()
                path_lower = parsed.path.lower()
                if host == "dmit.io" or host.endswith(".dmit.io"):
                    raise ValueError("WEBHOOK_URL 禁止指向 dmit.io 域名")
                is_third_party_im = (
                    "feishu.cn" in host
                    or "larksuite.com" in host
                    or "dingtalk.com" in host
                    or (
                        ("discord.com" in host or "discordapp.com" in host)
                        and "/api/webhooks" in path_lower
                    )
                    or "hooks.slack.com" in host
                )
                is_ntfy = (not is_third_party_im) and (
                    effective_format == "ntfy"
                    or "ntfy.sh" in host
                    or host.startswith("ntfy.")
                )
                if is_ntfy:
                    segments = [seg for seg in parsed.path.split("/") if seg]
                    if not segments:
                        raise ValueError(
                            "ntfy 模式下 WEBHOOK_URL 必须包含主题路径（例如 https://ntfy.example.com/my-topic）；若仅需更新 NTFY_TOKEN，请勿修改原 Webhook URL"
                        )

        for key, str_val in cleaned_updates.items():
            await self.set_value(key, str_val)

        return await self.get_grouped_settings()

    async def get_admin_credentials(self) -> tuple[str, str]:
        username = await self.get_value("admin_username", "admin")
        pw_hash = await self.get_value("admin_password_hash", "")
        return username, pw_hash

    async def set_admin_password(self, new_password: str) -> None:
        await self.set_value(
            "admin_password_hash",
            hash_password(new_password),
            group_name="auth",
            is_encrypted=False,
        )

    async def get_feed_token(self) -> str:
        return await self.get_value("feed_token", "")
