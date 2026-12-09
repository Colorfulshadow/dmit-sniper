"""Async NotificationHub with exponential backoff retry queue and secret-redacted audit logs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import logging
from typing import Any, Literal

import httpx

from backend.core.events import AsyncEventBus, SSEEvent
from backend.core.security import SecretManager
from backend.infra.db import (
    DatabaseManager,
    EventModel,
    EventRepository,
    NotificationDeliveryModel,
    NotificationDeliveryRepository,
    OrderModel,
    ProductModel,
    SystemSettingsRepository,
)
from backend.infra.notify.adapters import (
    BarkAdapter,
    NotificationDeliveryError,
    NotificationPayload,
    TelegramAdapter,
    WebhookAdapter,
    redact_sensitive_text,
)

logger = logging.getLogger(__name__)

ChannelName = Literal["telegram", "bark", "webhook"]


class NotificationHub:
    """Consumes pending `notification_deliveries` with up to 5 exponential backoff retries."""

    def __init__(
        self,
        db: DatabaseManager,
        secret_manager: SecretManager,
        *,
        event_bus: AsyncEventBus | None = None,
        http_client: httpx.AsyncClient | None = None,
        telegram_api_base: str = "https://api.telegram.org",
        max_attempts: int = 5,
        base_retry_delay_s: int = 5,
        poll_interval_s: float = 1.0,
    ) -> None:
        self.db = db
        self.secret_manager = secret_manager
        self.event_bus = event_bus
        self.max_attempts = max_attempts
        self.base_retry_delay_s = base_retry_delay_s
        self.poll_interval_s = poll_interval_s

        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=15.0, follow_redirects=False)
        self._telegram = TelegramAdapter(self._client, api_base_url=telegram_api_base)
        self._bark = BarkAdapter(self._client)
        self._webhook = WebhookAdapter(self._client)

        self._wake_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None
        self._unsubscribe_bus: Callable[[], None] | None = None
        self._stopping = False

    def wake(self) -> None:
        """Signal the background worker to sweep pending deliveries immediately."""
        self._wake_event.set()

    async def start(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._stopping = False
        if self.event_bus is not None and self._unsubscribe_bus is None:
            self._unsubscribe_bus = self.event_bus.on("event.created", self._on_bus_event)
        self._wake_event.set()
        self._worker_task = asyncio.create_task(
            self._run_loop(),
            name="dmit-notification-hub",
        )

    async def stop(self) -> None:
        self._stopping = True
        if self._unsubscribe_bus is not None:
            self._unsubscribe_bus()
            self._unsubscribe_bus = None
        self._wake_event.set()
        if self._worker_task is not None:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None
        if self._owns_client:
            await self._client.aclose()

    def _on_bus_event(self, _evt: SSEEvent) -> None:
        self._wake_event.set()

    async def _run_loop(self) -> None:
        while not self._stopping:
            try:
                await self.process_due_deliveries()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("NotificationHub sweep encountered an unexpected error")

            try:
                await asyncio.wait_for(
                    self._wake_event.wait(),
                    timeout=self.poll_interval_s,
                )
            except TimeoutError:
                pass
            finally:
                self._wake_event.clear()

    async def _load_channel_config(
        self,
        settings_repo: SystemSettingsRepository,
    ) -> dict[str, str]:
        keys = (
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
            "TELEGRAM_THREAD_ID",
            "BARK_URL",
            "BARK_LEVEL",
            "WEBHOOK_URL",
            "WEBHOOK_FORMAT",
            "NTFY_TOKEN",
        )
        cfg: dict[str, str] = {}
        for k in keys:
            cfg[k] = await settings_repo.get_value(k, "")
        return cfg

    async def _build_payload_for_event(
        self,
        session: Any,
        event: EventModel,
    ) -> NotificationPayload:
        product: ProductModel | None = (
            await session.get(ProductModel, event.pid) if event.pid is not None else None
        )
        order: OrderModel | None = (
            await session.get(OrderModel, event.order_id)
            if event.order_id is not None
            else None
        )

        product_name = ""
        region_code = ""
        line_tier = ""
        value_score: int | None = None
        value_grade = ""
        annual_usd: float | str | None = None
        order_usd: str | None = None
        invoice_url = ""

        if product is not None:
            product_name = product.name
            region_code = product.region_code
            line_tier = product.line_tier
            value_score = product.value_score
            value_grade = product.value_grade
            annual_usd = product.min_annual_usd

        if order is not None:
            if order.product_name:
                product_name = order.product_name
            if order.total_due_usd and order.total_due_usd != "0.00":
                order_usd = order.total_due_usd
            if order.invoice_url:
                invoice_url = order.invoice_url

        if not invoice_url and "viewinvoice.php" in (event.action_url or ""):
            invoice_url = event.action_url

        return NotificationPayload(
            event_id=event.id,
            kind=event.kind,
            severity=event.severity,
            title=event.title,
            message=event.message,
            pid=event.pid,
            order_id=event.order_id,
            product_name=product_name,
            region_code=region_code,
            line_tier=line_tier,
            value_score=value_score,
            value_grade=value_grade,
            annual_usd=annual_usd,
            order_usd=order_usd,
            action_url=event.action_url,
            invoice_url=invoice_url,
            ts=event.ts,
        )

    async def _dispatch_single(
        self,
        channel: str,
        payload: NotificationPayload,
        cfg: dict[str, str],
    ) -> dict[str, Any]:
        ch = channel.strip().lower()
        if ch == "telegram":
            return await self._telegram.send(
                payload,
                bot_token=cfg.get("TELEGRAM_BOT_TOKEN", ""),
                chat_id=cfg.get("TELEGRAM_CHAT_ID", ""),
                thread_id=cfg.get("TELEGRAM_THREAD_ID", ""),
            )
        if ch == "bark":
            return await self._bark.send(
                payload,
                bark_url=cfg.get("BARK_URL", ""),
                default_level=cfg.get("BARK_LEVEL", "timeSensitive") or "timeSensitive",
            )
        if ch == "webhook":
            return await self._webhook.send(
                payload,
                webhook_url=cfg.get("WEBHOOK_URL", ""),
                webhook_format=cfg.get("WEBHOOK_FORMAT", "json") or "json",
                ntfy_token=cfg.get("NTFY_TOKEN", ""),
            )
        raise NotificationDeliveryError(f"Unsupported notification channel: {channel}")

    def _is_channel_configured(self, channel: str, cfg: dict[str, str]) -> bool:
        ch = channel.strip().lower()
        if ch == "telegram":
            return bool(
                cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
                and cfg.get("TELEGRAM_CHAT_ID", "").strip()
            )
        if ch == "bark":
            return bool(cfg.get("BARK_URL", "").strip())
        if ch == "webhook":
            return bool(cfg.get("WEBHOOK_URL", "").strip())
        return False

    async def process_due_deliveries(
        self,
        *,
        now: int | None = None,
        limit: int = 25,
    ) -> int:
        """Process due pending notification_deliveries rows; returns count attempted."""
        async with self.db.session() as session:
            deliv_repo = NotificationDeliveryRepository(session)
            settings_repo = SystemSettingsRepository(session, self.secret_manager)
            due_rows = await deliv_repo.list_due_deliveries(now=now, limit=limit)
            if not due_rows:
                return 0

            cfg = await self._load_channel_config(settings_repo)
            secrets_list = [
                cfg.get("TELEGRAM_BOT_TOKEN", ""),
                cfg.get("BARK_URL", ""),
                cfg.get("WEBHOOK_URL", ""),
                cfg.get("NTFY_TOKEN", ""),
            ]

            work_items: list[tuple[int, str, NotificationPayload]] = []
            skipped = 0
            for row in due_rows:
                if not self._is_channel_configured(row.channel, cfg):
                    # Mark unconfigured channel failed immediately without 5 pointless retries
                    row.status = "failed"
                    row.attempts = max(1, row.attempts)
                    row.next_retry_at = None
                    row.error_summary = f"{row.channel} channel is not configured"
                    skipped += 1
                    continue
                event = await session.get(EventModel, row.event_id)
                if event is None:
                    row.status = "failed"
                    row.next_retry_at = None
                    row.error_summary = "Parent event missing"
                    skipped += 1
                    continue
                await deliv_repo.mark_sending(row.id)
                payload = await self._build_payload_for_event(session, event)
                work_items.append((row.id, row.channel, payload))

        processed = skipped
        for delivery_id, channel, payload in work_items:
            processed += 1
            try:
                await self._dispatch_single(channel, payload, cfg)
                async with self.db.session() as session:
                    await NotificationDeliveryRepository(session).mark_sent(delivery_id)
            except Exception as exc:
                redacted_err = redact_sensitive_text(str(exc), secrets_list)
                logger.warning(
                    "Delivery #%d via %s failed: %s",
                    delivery_id,
                    channel,
                    redacted_err,
                )
                async with self.db.session() as session:
                    await NotificationDeliveryRepository(session).mark_failed_or_retry(
                        delivery_id,
                        redacted_err,
                        max_attempts=self.max_attempts,
                        base_delay_s=self.base_retry_delay_s,
                        now=now,
                    )

        return processed

    async def send_test(self, channel: str) -> dict[str, Any]:
        """Send an immediate connectivity test to `telegram` | `bark` | `webhook`."""
        ch = channel.strip().lower()
        if ch not in {"telegram", "bark", "webhook"}:
            raise ValueError(f"Unsupported notification channel: {channel}")

        async with self.db.session() as session:
            settings_repo = SystemSettingsRepository(session, self.secret_manager)
            cfg = await self._load_channel_config(settings_repo)

        secrets_list = [
            cfg.get("TELEGRAM_BOT_TOKEN", ""),
            cfg.get("BARK_URL", ""),
            cfg.get("WEBHOOK_URL", ""),
            cfg.get("NTFY_TOKEN", ""),
        ]

        if not self._is_channel_configured(ch, cfg):
            raise NotificationDeliveryError(
                f"{ch.upper()} 尚未配置完整凭据，请先保存密钥后再测试"
            )

        payload = NotificationPayload(
            kind="system",
            severity="info",
            title=f"DMIT Sniper {ch.upper()} 连通性测试",
            message="如果您收到此条消息，说明通知推送链路、加密凭据读取与回执校验均已正常工作。",
        )

        try:
            await self._dispatch_single(ch, payload, cfg)
            async with self.db.session() as session:
                evt = await EventRepository(session).create_event(
                    kind="system",
                    severity="success",
                    title=f"{ch.upper()} 渠道连通性测试成功",
                    message="测试通知已投递并通过接收端回执校验。",
                )
                session.add(
                    NotificationDeliveryModel(
                        event_id=evt.id,
                        channel=ch,
                        status="sent",
                        attempts=1,
                        next_retry_at=None,
                        error_summary="",
                    )
                )
            if self.event_bus is not None:
                await self.event_bus.publish(
                    "event.created",
                    {
                        "kind": "system",
                        "severity": "success",
                        "title": f"{ch.upper()} 渠道连通性测试成功",
                    },
                )
            return {
                "ok": True,
                "success": True,
                "channel": ch,
                "message": f"{ch.upper()} 测试消息已投递成功并通过回执校验",
            }
        except Exception as exc:
            redacted_err = redact_sensitive_text(str(exc), secrets_list)
            async with self.db.session() as session:
                evt = await EventRepository(session).create_event(
                    kind="system",
                    severity="warning",
                    title=f"{ch.upper()} 渠道连通性测试失败",
                    message=redacted_err,
                )
                session.add(
                    NotificationDeliveryModel(
                        event_id=evt.id,
                        channel=ch,
                        status="failed",
                        attempts=1,
                        next_retry_at=None,
                        error_summary=redacted_err,
                    )
                )
            raise NotificationDeliveryError(redacted_err) from exc
