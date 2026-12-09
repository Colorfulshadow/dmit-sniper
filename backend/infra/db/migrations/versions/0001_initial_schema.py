"""Initial 9-table DMIT Sniper schema with partial active order unique index.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-09 17:40:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())
    if "products" in existing_tables:
        return

    # 1. products
    op.create_table(
        "products",
        sa.Column("pid", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("is_special", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("probe_tier", sa.String(length=32), nullable=False, server_default="watchlist"),
        sa.Column("stock_status", sa.String(length=32), nullable=False, server_default="unknown"),
        sa.Column("region_code", sa.String(length=16), nullable=False, server_default="OTHER"),
        sa.Column("line_tier", sa.String(length=16), nullable=False, server_default="other"),
        sa.Column("cpu_cores", sa.Float(), nullable=False, server_default="0"),
        sa.Column("ram_gb", sa.Float(), nullable=False, server_default="0"),
        sa.Column("disk_gb", sa.Float(), nullable=False, server_default="0"),
        sa.Column("traffic_gb", sa.Float(), nullable=False, server_default="0"),
        sa.Column("port_gbps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("raw_specs", sa.Text(), nullable=False, server_default=""),
        sa.Column("cycles_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("options_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("min_annual_usd", sa.Float(), nullable=True),
        sa.Column("best_cycle", sa.String(length=32), nullable=True),
        sa.Column("value_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("value_grade", sa.String(length=8), nullable=False, server_default="-"),
        sa.Column("discovery_source", sa.String(length=32), nullable=False, server_default="manual"),
        sa.Column("first_seen_at", sa.Integer(), nullable=False),
        sa.Column("last_probed_at", sa.Integer(), nullable=True),
        sa.Column("last_probe_ms", sa.Integer(), nullable=True),
        sa.Column("last_in_stock_at", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("pid"),
    )
    op.create_index("ix_products_is_special", "products", ["is_special"])
    op.create_index("ix_products_probe_tier", "products", ["probe_tier"])
    op.create_index("ix_products_stock_status", "products", ["stock_status"])
    op.create_index("ix_products_region_code", "products", ["region_code"])
    op.create_index("ix_products_line_tier", "products", ["line_tier"])
    op.create_index("ix_products_value_score", "products", ["value_score"])

    # 2. pid_watch_rules
    op.create_table(
        "pid_watch_rules",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("pid", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(length=32), nullable=False, server_default="watch_only"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="armed"),
        sa.Column("preferred_cycles_json", sa.Text(), nullable=False),
        sa.Column("max_order_usd", sa.String(length=32), nullable=True),
        sa.Column("expected_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("payment_policy", sa.String(length=32), nullable=False, server_default="credit_or_manual"),
        sa.Column("custom_options_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("channels_json", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["pid"], ["products.pid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("pid"),
    )
    op.create_index("ix_pid_watch_rules_pid", "pid_watch_rules", ["pid"], unique=True)
    op.create_index("ix_pid_watch_rules_status", "pid_watch_rules", ["status"])

    # 3. value_snipe_rules
    op.create_table(
        "value_snipe_rules",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("preset_code", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("scope", sa.String(length=32), nullable=False, server_default="special_and_new"),
        sa.Column("action", sa.String(length=32), nullable=False, server_default="notify_only"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="armed"),
        sa.Column("regions_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("tiers_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("include_keyword", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("exclude_keyword", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("min_cpu", sa.Float(), nullable=False, server_default="0"),
        sa.Column("min_ram_gb", sa.Float(), nullable=False, server_default="0"),
        sa.Column("min_disk_gb", sa.Float(), nullable=False, server_default="0"),
        sa.Column("min_traffic_gb", sa.Float(), nullable=False, server_default="0"),
        sa.Column("min_value_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_annual_usd", sa.String(length=32), nullable=True),
        sa.Column("max_order_usd", sa.String(length=32), nullable=True),
        sa.Column("preferred_cycles_json", sa.Text(), nullable=False),
        sa.Column("payment_policy", sa.String(length=32), nullable=False, server_default="credit_or_manual"),
        sa.Column("max_orders", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("matched_orders_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("armed_since_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("channels_json", sa.Text(), nullable=False),
        sa.Column("last_eval_note", sa.Text(), nullable=False, server_default=""),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_value_snipe_rules_status", "value_snipe_rules", ["status"])

    # 4. orders
    op.create_table(
        "orders",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("pid", sa.Integer(), nullable=False),
        sa.Column("product_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("trigger_source", sa.String(length=32), nullable=False),
        sa.Column("trigger_rule_id", sa.Integer(), nullable=True),
        sa.Column("mode", sa.String(length=32), nullable=False, server_default="dry_run"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="queued"),
        sa.Column("billing_cycle", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("total_due_usd", sa.String(length=32), nullable=False, server_default="0.00"),
        sa.Column("payment_used", sa.String(length=32), nullable=False, server_default="none"),
        sa.Column("gateway_code", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("dmit_order_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("dmit_invoice_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("invoice_url", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("is_paid", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("error_detail", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("finished_at", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["pid"], ["products.pid"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        "ix_orders_idempotency_key",
        "orders",
        ["idempotency_key"],
        unique=True,
    )
    op.create_index("ix_orders_pid", "orders", ["pid"])
    op.create_index("ix_orders_status", "orders", ["status"])
    op.create_index("ix_orders_created_at", "orders", ["created_at"])
    op.create_index(
        "uq_orders_active_pid",
        "orders",
        ["pid"],
        unique=True,
        sqlite_where=sa.text(
            "status IN ('queued', 'verifying', 'submitting', 'needs_review')"
        ),
    )

    # 5. events
    op.create_table(
        "events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ts", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False, server_default="info"),
        sa.Column("pid", sa.Integer(), nullable=True),
        sa.Column("order_id", sa.Integer(), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("message", sa.Text(), nullable=False, server_default=""),
        sa.Column("action_url", sa.String(length=512), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["pid"], ["products.pid"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_events_ts", "events", ["ts"])
    op.create_index("ix_events_kind", "events", ["kind"])
    op.create_index("ix_events_pid", "events", ["pid"])

    # 6. notification_deliveries
    op.create_table(
        "notification_deliveries",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.Integer(), nullable=True),
        sa.Column("error_summary", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["event_id"], ["events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_notification_deliveries_event_id",
        "notification_deliveries",
        ["event_id"],
    )
    op.create_index(
        "ix_notification_deliveries_status",
        "notification_deliveries",
        ["status"],
    )
    op.create_index(
        "ix_notification_deliveries_next_retry_at",
        "notification_deliveries",
        ["next_retry_at"],
    )

    # 7. pid_frontier_state
    op.create_table(
        "pid_frontier_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("max_known_valid_pid", sa.Integer(), nullable=False, server_default="218"),
        sa.Column("frontier_window_size", sa.Integer(), nullable=False, server_default="15"),
        sa.Column("cursor_pid", sa.Integer(), nullable=False, server_default="219"),
        sa.Column("probed_empty_pids_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("seen_announcements_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("last_frontier_scan_at", sa.Integer(), nullable=True),
        sa.Column("last_announcement_poll_at", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    # 8. browser_session_state
    op.create_table(
        "browser_session_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("health_status", sa.String(length=32), nullable=False, server_default="unconfigured"),
        sa.Column("masked_email", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("credit_balance_usd", sa.String(length=32), nullable=True),
        sa.Column("cart_item_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_gateways_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("cookie_expires_at", sa.Integer(), nullable=True),
        sa.Column("last_verified_at", sa.Integer(), nullable=True),
        sa.Column("last_gate_ray_id", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("last_error_message", sa.Text(), nullable=False, server_default=""),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    # 9. system_settings
    op.create_table(
        "system_settings",
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("group_name", sa.String(length=64), nullable=False),
        sa.Column("value_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_encrypted", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )
    op.create_index("ix_system_settings_group_name", "system_settings", ["group_name"])


def downgrade() -> None:
    op.drop_table("system_settings")
    op.drop_table("browser_session_state")
    op.drop_table("pid_frontier_state")
    op.drop_table("notification_deliveries")
    op.drop_table("events")
    op.drop_table("orders")
    op.drop_table("value_snipe_rules")
    op.drop_table("pid_watch_rules")
    op.drop_table("products")
