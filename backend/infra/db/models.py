"""SQLAlchemy 2.0 ORM models for all 9 tables (03-数据与接口.md §1.1 & §1.2)."""

from __future__ import annotations

import json
import time
from typing import Any

from sqlalchemy import (
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    inspect as sa_inspect,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _now_ts() -> int:
    return int(time.time())


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except Exception:
        return fallback


class Base(DeclarativeBase):
    """Base declarative class for all SQLite ORM models."""


class ProductModel(Base):
    """1. products — DMIT WHMCS product catalog & special PID tracking state."""

    __tablename__ = "products"

    pid: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_special: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, index=True
    )
    probe_tier: Mapped[str] = mapped_column(
        String(32), default="watchlist", nullable=False, index=True
    )
    stock_status: Mapped[str] = mapped_column(
        String(32), default="unknown", nullable=False, index=True
    )
    region_code: Mapped[str] = mapped_column(
        String(16), default="OTHER", nullable=False, index=True
    )
    line_tier: Mapped[str] = mapped_column(
        String(16), default="other", nullable=False, index=True
    )
    cpu_cores: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    ram_gb: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    disk_gb: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    traffic_gb: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    port_gbps: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    raw_specs: Mapped[str] = mapped_column(Text, default="", nullable=False)
    cycles_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    options_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    min_annual_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_cycle: Mapped[str | None] = mapped_column(String(32), nullable=True)
    value_score: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, index=True
    )
    value_grade: Mapped[str] = mapped_column(String(8), default="-", nullable=False)
    discovery_source: Mapped[str] = mapped_column(
        String(32), default="manual", nullable=False
    )
    first_seen_at: Mapped[int] = mapped_column(
        Integer, default=_now_ts, nullable=False
    )
    last_probed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_probe_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_in_stock_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    pid_rule: Mapped[PidWatchRuleModel | None] = relationship(
        "PidWatchRuleModel",
        back_populates="product",
        uselist=False,
        lazy="selectin",
        cascade="all, delete-orphan",
    )

    def to_dict(self, *, include_rule: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "pid": self.pid,
            "name": self.name,
            "is_special": self.is_special,
            "probe_tier": self.probe_tier,
            "stock_status": self.stock_status,
            "region_code": self.region_code,
            "line_tier": self.line_tier,
            "cpu_cores": self.cpu_cores,
            "ram_gb": self.ram_gb,
            "disk_gb": self.disk_gb,
            "traffic_gb": self.traffic_gb,
            "port_gbps": self.port_gbps,
            "raw_specs": self.raw_specs,
            "cycles": _safe_json_loads(self.cycles_json, {}),
            "options": _safe_json_loads(self.options_json, {}),
            "min_annual_usd": self.min_annual_usd,
            "best_cycle": self.best_cycle,
            "value_score": self.value_score,
            "value_grade": self.value_grade,
            "discovery_source": self.discovery_source,
            "first_seen_at": self.first_seen_at,
            "last_probed_at": self.last_probed_at,
            "last_probe_ms": self.last_probe_ms,
            "last_in_stock_at": self.last_in_stock_at,
        }
        if include_rule:
            insp = sa_inspect(self)
            if "pid_rule" in insp.unloaded:
                data["pid_rule"] = None
            else:
                data["pid_rule"] = (
                    self.pid_rule.to_dict() if self.pid_rule is not None else None
                )
        return data


class PidWatchRuleModel(Base):
    """2. pid_watch_rules — 1:0..1 single-PID restock watch / dry-run / auto-buy rule."""

    __tablename__ = "pid_watch_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pid: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("products.pid", ondelete="CASCADE"),
        unique=True,
        nullable=False,
        index=True,
    )
    mode: Mapped[str] = mapped_column(
        String(32), default="watch_only", nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(32), default="armed", nullable=False, index=True
    )
    preferred_cycles_json: Mapped[str] = mapped_column(
        Text,
        default='["annually","biennially","semiannually","quarterly"]',
        nullable=False,
    )
    max_order_usd: Mapped[str | None] = mapped_column(String(32), nullable=True)
    expected_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    payment_policy: Mapped[str] = mapped_column(
        String(32), default="credit_or_manual", nullable=False
    )
    custom_options_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    channels_json: Mapped[str] = mapped_column(
        Text, default='["telegram","bark","webhook"]', nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, default=_now_ts, nullable=False)

    product: Mapped[ProductModel] = relationship(
        "ProductModel",
        back_populates="pid_rule",
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "pid": self.pid,
            "mode": self.mode,
            "status": self.status,
            "preferred_cycles": _safe_json_loads(self.preferred_cycles_json, []),
            "max_order_usd": self.max_order_usd,
            "expected_name": self.expected_name,
            "payment_policy": self.payment_policy,
            "custom_options": _safe_json_loads(self.custom_options_json, {}),
            "channels": _safe_json_loads(self.channels_json, []),
            "version": self.version,
            "updated_at": self.updated_at,
        }


class ValueSnipeRuleModel(Base):
    """3. value_snipe_rules — Multi-dimensional value criteria snipe & preset rules."""

    __tablename__ = "value_snipe_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    preset_code: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    scope: Mapped[str] = mapped_column(
        String(32), default="special_and_new", nullable=False
    )
    action: Mapped[str] = mapped_column(
        String(32), default="notify_only", nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(32), default="armed", nullable=False, index=True
    )
    regions_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    tiers_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    include_keyword: Mapped[str] = mapped_column(
        String(255), default="", nullable=False
    )
    exclude_keyword: Mapped[str] = mapped_column(
        String(255), default="", nullable=False
    )
    min_cpu: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    min_ram_gb: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    min_disk_gb: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    min_traffic_gb: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    min_value_score: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_annual_usd: Mapped[str | None] = mapped_column(String(32), nullable=True)
    max_order_usd: Mapped[str | None] = mapped_column(String(32), nullable=True)
    preferred_cycles_json: Mapped[str] = mapped_column(
        Text,
        default='["annually","biennially","semiannually","quarterly"]',
        nullable=False,
    )
    payment_policy: Mapped[str] = mapped_column(
        String(32), default="credit_or_manual", nullable=False
    )
    max_orders: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    matched_orders_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    armed_since_seq: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    channels_json: Mapped[str] = mapped_column(
        Text, default='["telegram","bark","webhook"]', nullable=False
    )
    last_eval_note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, default=_now_ts, nullable=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "preset_code": self.preset_code,
            "scope": self.scope,
            "action": self.action,
            "status": self.status,
            "regions": _safe_json_loads(self.regions_json, []),
            "tiers": _safe_json_loads(self.tiers_json, []),
            "include_keyword": self.include_keyword,
            "exclude_keyword": self.exclude_keyword,
            "min_cpu": self.min_cpu,
            "min_ram_gb": self.min_ram_gb,
            "min_disk_gb": self.min_disk_gb,
            "min_traffic_gb": self.min_traffic_gb,
            "min_value_score": self.min_value_score,
            "max_annual_usd": self.max_annual_usd,
            "max_order_usd": self.max_order_usd,
            "preferred_cycles": _safe_json_loads(self.preferred_cycles_json, []),
            "payment_policy": self.payment_policy,
            "max_orders": self.max_orders,
            "matched_orders_count": self.matched_orders_count,
            "armed_since_seq": self.armed_since_seq,
            "channels": _safe_json_loads(self.channels_json, []),
            "last_eval_note": self.last_eval_note,
            "version": self.version,
            "updated_at": self.updated_at,
        }


ACTIVE_ORDER_STATUSES = ("queued", "verifying", "submitting", "needs_review")


class OrderModel(Base):
    """4. orders — Automated snipe & dry-run checkout execution records."""

    __tablename__ = "orders"
    __table_args__ = (
        Index(
            "uq_orders_active_pid",
            "pid",
            unique=True,
            sqlite_where=text(
                "status IN ('queued', 'verifying', 'submitting', 'needs_review')"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(
        String(255), unique=True, nullable=False, index=True
    )
    pid: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("products.pid", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    product_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    trigger_source: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger_rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mode: Mapped[str] = mapped_column(String(32), default="dry_run", nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default="queued", nullable=False, index=True
    )
    billing_cycle: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    total_due_usd: Mapped[str] = mapped_column(
        String(32), default="0.00", nullable=False
    )
    payment_used: Mapped[str] = mapped_column(
        String(32), default="none", nullable=False
    )
    gateway_code: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    dmit_order_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    dmit_invoice_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    invoice_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    is_paid: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    error_detail: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[int] = mapped_column(
        Integer, default=_now_ts, nullable=False, index=True
    )
    finished_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "idempotency_key": self.idempotency_key,
            "pid": self.pid,
            "product_name": self.product_name,
            "trigger_source": self.trigger_source,
            "trigger_rule_id": self.trigger_rule_id,
            "mode": self.mode,
            "status": self.status,
            "billing_cycle": self.billing_cycle,
            "total_due_usd": self.total_due_usd,
            "payment_used": self.payment_used,
            "gateway_code": self.gateway_code,
            "dmit_order_id": self.dmit_order_id,
            "dmit_invoice_id": self.dmit_invoice_id,
            "invoice_url": self.invoice_url,
            "is_paid": self.is_paid,
            "error_detail": self.error_detail,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class EventModel(Base):
    """5. events — Real-time operational activity & alert audit log."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[int] = mapped_column(Integer, default=_now_ts, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(16), default="info", nullable=False)
    pid: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("products.pid", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    order_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("orders.id", ondelete="SET NULL"),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    action_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)

    deliveries: Mapped[list[NotificationDeliveryModel]] = relationship(
        "NotificationDeliveryModel",
        back_populates="event",
        lazy="selectin",
        cascade="all, delete-orphan",
    )

    def to_dict(self, *, include_deliveries: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "ts": self.ts,
            "kind": self.kind,
            "severity": self.severity,
            "pid": self.pid,
            "order_id": self.order_id,
            "title": self.title,
            "message": self.message,
            "action_url": self.action_url,
        }
        if include_deliveries:
            insp = sa_inspect(self)
            if "deliveries" in insp.unloaded:
                data["deliveries"] = []
            else:
                data["deliveries"] = [d.to_dict() for d in self.deliveries]
        return data


class NotificationDeliveryModel(Base):
    """6. notification_deliveries — Per-channel outbound delivery receipts & retry queue."""

    __tablename__ = "notification_deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default="pending", nullable=False, index=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_retry_at: Mapped[int | None] = mapped_column(
        Integer, nullable=True, index=True
    )
    error_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)

    event: Mapped[EventModel] = relationship(
        "EventModel",
        back_populates="deliveries",
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "event_id": self.event_id,
            "channel": self.channel,
            "status": self.status,
            "attempts": self.attempts,
            "next_retry_at": self.next_retry_at,
            "error_summary": self.error_summary,
        }


class PidFrontierStateModel(Base):
    """7. pid_frontier_state — Singleton (id=1) forward PID sniffer & announcement hash cursor."""

    __tablename__ = "pid_frontier_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    max_known_valid_pid: Mapped[int] = mapped_column(
        Integer, default=218, nullable=False
    )
    frontier_window_size: Mapped[int] = mapped_column(
        Integer, default=15, nullable=False
    )
    cursor_pid: Mapped[int] = mapped_column(Integer, default=219, nullable=False)
    probed_empty_pids_json: Mapped[str] = mapped_column(
        Text, default="{}", nullable=False
    )
    seen_announcements_json: Mapped[str] = mapped_column(
        Text, default="{}", nullable=False
    )
    last_frontier_scan_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_announcement_poll_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[int] = mapped_column(Integer, default=_now_ts, nullable=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_known_valid_pid": self.max_known_valid_pid,
            "frontier_window_size": self.frontier_window_size,
            "cursor_pid": self.cursor_pid,
            "probed_empty_pids": _safe_json_loads(self.probed_empty_pids_json, {}),
            "seen_announcements": _safe_json_loads(self.seen_announcements_json, {}),
            "last_frontier_scan_at": self.last_frontier_scan_at,
            "last_announcement_poll_at": self.last_announcement_poll_at,
            "updated_at": self.updated_at,
        }


class BrowserSessionStateModel(Base):
    """8. browser_session_state — Singleton (id=1) browser health & account balance snapshot."""

    __tablename__ = "browser_session_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    health_status: Mapped[str] = mapped_column(
        String(32), default="unconfigured", nullable=False
    )
    masked_email: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    credit_balance_usd: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cart_item_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    available_gateways_json: Mapped[str] = mapped_column(
        Text, default="[]", nullable=False
    )
    cookie_expires_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_verified_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_gate_ray_id: Mapped[str] = mapped_column(
        String(128), default="", nullable=False
    )
    last_error_message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, default=_now_ts, nullable=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "health_status": self.health_status,
            "masked_email": self.masked_email,
            "credit_balance_usd": self.credit_balance_usd,
            "cart_item_count": self.cart_item_count,
            "available_gateways": _safe_json_loads(self.available_gateways_json, []),
            "cookie_expires_at": self.cookie_expires_at,
            "last_verified_at": self.last_verified_at,
            "last_gate_ray_id": self.last_gate_ray_id,
            "last_error_message": self.last_error_message,
            "updated_at": self.updated_at,
        }


class SystemSettingModel(Base):
    """9. system_settings — Grouped key-value configuration & Fernet-encrypted credentials."""

    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    group_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    value_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    is_encrypted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, default=_now_ts, nullable=False)
