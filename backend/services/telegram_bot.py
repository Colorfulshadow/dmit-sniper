"""Telegram Bot bidirectional command & inline callback controller (REQ-12, Q-03)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import html
import logging
import re
from typing import Any

import httpx

from backend.config import Settings
from backend.core.events import AsyncEventBus
from backend.core.security import SecretManager
from backend.core.types import BrowserDriverAdapter
from backend.domain.parser import classify_pid_page, extract_pids_from_announcement
from backend.domain.valuation import (
    detect_line_tier,
    detect_region,
    parse_hardware,
    score_product,
)
from backend.infra.browser.adapter import PRIORITY_INTERACTIVE
from backend.infra.db import (
    BrowserSessionRepository,
    DatabaseManager,
    EventRepository,
    OrderRepository,
    PidWatchRuleRepository,
    ProductRepository,
    SystemSettingsRepository,
    ValueSnipeRuleRepository,
)
from backend.infra.notify.adapters import assert_not_dmit_host, redact_sensitive_text
from backend.services.checkout import CheckoutOrchestrator

logger = logging.getLogger(__name__)

_CENT = Decimal("0.01")
_VALID_CYCLES = {
    "monthly",
    "quarterly",
    "semiannually",
    "annually",
    "biennially",
    "triennially",
}


def _extract_first_pid(raw: str) -> int | None:
    token = raw.strip()
    if token.isdigit() and int(token) > 0:
        return int(token)
    pids = extract_pids_from_announcement(token)
    if pids:
        return pids[0]
    m = re.search(r"\b(\d{1,6})\b", token)
    return int(m.group(1)) if m and int(m.group(1)) > 0 else None


class TelegramBotController:
    """Handles whitelisted Telegram Bot /status, /probe, /watch, /snipe, /pause, forwarded links, and inline callbacks."""

    def __init__(
        self,
        db: DatabaseManager,
        settings: Settings,
        secret_manager: SecretManager,
        *,
        browser: BrowserDriverAdapter | None = None,
        checkout: CheckoutOrchestrator | None = None,
        probe_callback: Callable[[int], Awaitable[dict[str, Any]]] | None = None,
        pause_scheduler_callback: Callable[[bool], Awaitable[None] | None] | None = None,
        event_bus: AsyncEventBus | None = None,
        http_client: httpx.AsyncClient | None = None,
        api_base_url: str = "https://api.telegram.org",
        poll_timeout_s: int = 15,
    ) -> None:
        self.db = db
        self.settings = settings
        self.secret_manager = secret_manager
        self.browser = browser
        self.checkout = checkout
        self.probe_callback = probe_callback
        self.pause_scheduler_callback = pause_scheduler_callback
        self.event_bus = event_bus
        self._api_base_url = api_base_url.rstrip("/")
        self._poll_timeout_s = poll_timeout_s

        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=25.0, follow_redirects=False)
        self._offset: int = 0
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    @property
    def dmit_base_url(self) -> str:
        if self.browser is not None:
            b_url = getattr(self.browser, "dmit_base_url", None)
            if isinstance(b_url, str) and b_url.strip():
                return b_url.rstrip("/")
        return self.settings.DMIT_BASE_URL.rstrip("/")

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(
            self._poll_loop(),
            name="dmit-telegram-bot-poller",
        )

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._owns_client:
            await self._client.aclose()

    async def _load_runtime_tg_config(self) -> tuple[str, bool, set[int]]:
        async with self.db.session() as session:
            repo = SystemSettingsRepository(session, self.secret_manager)
            token = (await repo.get_value("TELEGRAM_BOT_TOKEN", self.settings.TELEGRAM_BOT_TOKEN)).strip()
            enabled = await repo.get_bool(
                "TELEGRAM_ENABLE_COMMANDS",
                self.settings.TELEGRAM_ENABLE_COMMANDS,
            )
            allowed_raw = await repo.get_value(
                "TELEGRAM_ALLOWED_IDS",
                self.settings.TELEGRAM_ALLOWED_IDS,
            )

        allowed: set[int] = set()
        for part in allowed_raw.split(","):
            item = part.strip()
            if not item:
                continue
            with contextlib.suppress(ValueError):
                allowed.add(int(item))
        return token, enabled, allowed

    async def _poll_loop(self) -> None:
        while not self._stopping:
            try:
                token, enabled, _allowed = await self._load_runtime_tg_config()
                if not enabled or not token:
                    await asyncio.sleep(3.0)
                    continue

                url = f"{self._api_base_url}/bot{token}/getUpdates"
                assert_not_dmit_host(url)
                resp = await self._client.get(
                    url,
                    params={
                        "offset": self._offset,
                        "timeout": self._poll_timeout_s,
                        "allowed_updates": '["message","callback_query"]',
                    },
                    timeout=self._poll_timeout_s + 10.0,
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    if isinstance(payload, dict) and payload.get("ok") is True:
                        for upd in payload.get("result") or []:
                            upd_id = int(upd.get("update_id", 0))
                            if upd_id >= self._offset:
                                self._offset = upd_id + 1
                            await self.handle_update(upd)
                else:
                    await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Telegram getUpdates poll warning: %s",
                    redact_sensitive_text(str(exc)),
                )
                await asyncio.sleep(3.0)

    async def _send_reply(
        self,
        bot_token: str,
        chat_id: int | str,
        text: str,
        *,
        thread_id: int | None = None,
        inline_keyboard: list[list[dict[str, str]]] | None = None,
    ) -> None:
        if not bot_token:
            return
        url = f"{self._api_base_url}/bot{bot_token}/sendMessage"
        assert_not_dmit_host(url)
        body: dict[str, Any] = {
            "chat_id": chat_id,
            "text": html.escape(text),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if thread_id is not None:
            body["message_thread_id"] = thread_id
        if inline_keyboard:
            body["reply_markup"] = {"inline_keyboard": inline_keyboard}
        await self._client.post(url, json=body, timeout=15.0)

    async def _answer_callback(
        self,
        bot_token: str,
        callback_query_id: str,
        text: str = "",
    ) -> None:
        if not bot_token or not callback_query_id:
            return
        url = f"{self._api_base_url}/bot{bot_token}/answerCallbackQuery"
        assert_not_dmit_host(url)
        await self._client.post(
            url,
            json={"callback_query_id": callback_query_id, "text": text[:180]},
            timeout=10.0,
        )

    async def _record_unauthorized_audit(
        self,
        user_id: int | None,
        chat_id: int | None,
        summary: str,
    ) -> None:
        logger.warning(
            "Rejected unauthorized Telegram command from user_id=%s chat_id=%s (%s)",
            user_id,
            chat_id,
            summary,
        )
        async with self.db.session() as session:
            evt = await EventRepository(session).create_event(
                kind="system",
                severity="warning",
                title="静默拦截未授权 Telegram 指令请求",
                message=f"未在白名单内的 Telegram 请求已被拒绝 (user_id={user_id}, chat_id={chat_id})",
            )
            evt_dict = evt.to_dict()
        if self.event_bus is not None:
            await self.event_bus.publish("event.created", evt_dict)

    async def handle_update(self, update: dict[str, Any]) -> dict[str, Any]:
        """Process a single Telegram Update dict; returns structured outcome for diagnostics/tests."""
        bot_token, enabled, allowed_ids = await self._load_runtime_tg_config()
        if not enabled:
            return {"handled": False, "reason": "commands_disabled"}

        if "callback_query" in update and isinstance(update["callback_query"], dict):
            return await self._handle_callback_query(
                update["callback_query"],
                bot_token=bot_token,
                allowed_ids=allowed_ids,
            )

        msg = update.get("message")
        if not isinstance(msg, dict):
            return {"handled": False, "reason": "unsupported_update"}

        from_user = msg.get("from") or {}
        chat = msg.get("chat") or {}
        user_id = int(from_user["id"]) if "id" in from_user else None
        chat_id = int(chat["id"]) if "id" in chat else None
        thread_id = int(msg["message_thread_id"]) if "message_thread_id" in msg else None
        raw_text = str(msg.get("text") or msg.get("caption") or "").strip()

        is_authorized = bool(allowed_ids) and (
            (user_id is not None and user_id in allowed_ids)
            or (chat_id is not None and chat_id in allowed_ids)
        )
        if not is_authorized:
            await self._record_unauthorized_audit(user_id, chat_id, raw_text[:40])
            return {"handled": False, "authorized": False, "reason": "unauthorized"}

        if not raw_text or chat_id is None:
            return {"handled": False, "authorized": True, "reason": "empty_text"}

        # Command dispatch
        if raw_text.startswith("/"):
            parts = raw_text.split()
            cmd = parts[0].split("@", 1)[0].lower()
            args = parts[1:]

            if cmd == "/status":
                reply = await self._cmd_status()
                await self._send_reply(bot_token, chat_id, reply, thread_id=thread_id)
                return {"handled": True, "authorized": True, "command": "status"}

            if cmd == "/probe":
                pid = _extract_first_pid(" ".join(args))
                if pid is None:
                    await self._send_reply(
                        bot_token,
                        chat_id,
                        "用法: /probe <PID或购买链接>，例如 /probe 186",
                        thread_id=thread_id,
                    )
                    return {"handled": True, "authorized": True, "command": "probe_usage"}
                reply, kb = await self._probe_and_format(pid)
                await self._send_reply(
                    bot_token,
                    chat_id,
                    reply,
                    thread_id=thread_id,
                    inline_keyboard=kb,
                )
                return {"handled": True, "authorized": True, "command": "probe", "pid": pid}

            if cmd == "/watch":
                pid = _extract_first_pid(" ".join(args))
                if pid is None:
                    await self._send_reply(
                        bot_token,
                        chat_id,
                        "用法: /watch <PID>，例如 /watch 186",
                        thread_id=thread_id,
                    )
                    return {"handled": True, "authorized": True, "command": "watch_usage"}
                reply = await self._cmd_watch(pid)
                await self._send_reply(bot_token, chat_id, reply, thread_id=thread_id)
                return {"handled": True, "authorized": True, "command": "watch", "pid": pid}

            if cmd == "/snipe":
                return await self._cmd_snipe(
                    args,
                    bot_token=bot_token,
                    chat_id=chat_id,
                    thread_id=thread_id,
                )

            if cmd == "/pause":
                target_arg = args[0].strip().lower() if args else "monitor"
                reply = await self._cmd_pause(target_arg)
                await self._send_reply(bot_token, chat_id, reply, thread_id=thread_id)
                return {"handled": True, "authorized": True, "command": "pause"}

            if cmd == "/resume":
                target_arg = args[0].strip().lower() if args else "monitor"
                reply = await self._cmd_resume(target_arg)
                await self._send_reply(bot_token, chat_id, reply, thread_id=thread_id)
                return {"handled": True, "authorized": True, "command": "resume"}

        # Free-text / forwarded link recognition containing cart.php / pid=
        extracted_pids = extract_pids_from_announcement(raw_text)
        if extracted_pids:
            pid = extracted_pids[0]
            reply, kb = await self._probe_and_format(pid)
            await self._send_reply(
                bot_token,
                chat_id,
                reply,
                thread_id=thread_id,
                inline_keyboard=kb,
            )
            return {
                "handled": True,
                "authorized": True,
                "command": "forwarded_link_probe",
                "pid": pid,
            }

        return {"handled": False, "authorized": True, "reason": "unrecognized_text"}

    async def _handle_callback_query(
        self,
        cb: dict[str, Any],
        *,
        bot_token: str,
        allowed_ids: set[int],
    ) -> dict[str, Any]:
        cb_id = str(cb.get("id") or "")
        from_user = cb.get("from") or {}
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        user_id = int(from_user["id"]) if "id" in from_user else None
        chat_id = int(chat["id"]) if "id" in chat else user_id
        thread_id = int(msg["message_thread_id"]) if "message_thread_id" in msg else None
        data = str(cb.get("data") or "").strip()

        is_authorized = bool(allowed_ids) and (
            (user_id is not None and user_id in allowed_ids)
            or (chat_id is not None and chat_id in allowed_ids)
        )
        if not is_authorized:
            await self._record_unauthorized_audit(user_id, chat_id, f"cb:{data[:30]}")
            return {"handled": False, "authorized": False, "reason": "unauthorized"}

        parts = data.split(":")
        action = parts[0].lower() if parts else ""
        pid = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None
        if pid is None or chat_id is None:
            await self._answer_callback(bot_token, cb_id, "无效的按钮参数")
            return {"handled": False, "authorized": True, "reason": "invalid_callback"}

        if action == "watch":
            reply = await self._cmd_watch(pid)
            await self._answer_callback(bot_token, cb_id, f"PID #{pid} 已加入高频盯盘")
            await self._send_reply(bot_token, chat_id, reply, thread_id=thread_id)
            return {"handled": True, "authorized": True, "callback": "watch", "pid": pid}

        if action == "snipe":
            explicit_cap = parts[2] if len(parts) >= 3 else ""
            await self._answer_callback(bot_token, cb_id, f"正在激活 PID #{pid} 抢购任务...")
            res = await self._execute_snipe_for_pid(pid, explicit_cap or None)
            await self._send_reply(bot_token, chat_id, res["reply"], thread_id=thread_id)
            return {
                "handled": True,
                "authorized": True,
                "callback": "snipe",
                "pid": pid,
                "order_id": res.get("order_id"),
            }

        await self._answer_callback(bot_token, cb_id, "未知操作")
        return {"handled": False, "authorized": True, "reason": "unknown_callback"}

    async def _cmd_status(self) -> str:
        async with self.db.session() as session:
            b_state = await BrowserSessionRepository(session).get_state()
            pid_rules = await PidWatchRuleRepository(session).list_rules(status="armed")
            val_rules = await ValueSnipeRuleRepository(session).list_rules(status="armed")
            used_24h = await OrderRepository(session).count_recent_auto_orders()
            settings_repo = SystemSettingsRepository(session, self.secret_manager)
            live_on = await settings_repo.get_bool(
                "ENABLE_LIVE_ORDERS", self.settings.ENABLE_LIVE_ORDERS
            )
            limit_24h = await settings_repo.get_int(
                "GLOBAL_DAILY_ORDER_LIMIT", self.settings.GLOBAL_DAILY_ORDER_LIMIT
            )
            scheduler_paused = await settings_repo.get_bool(
                "SCHEDULER_PAUSED", self.settings.SCHEDULER_PAUSED
            )

        return (
            "📊 DMIT Sniper 实时守护状态\n"
            f"• 监控调度: {'⏸ 已手动暂停 (/resume 恢复)' if scheduler_paused else '▶️ 自动轮询中 (/pause 暂停)'}\n"
            f"• 浏览器会话: {b_state.health_status} ({b_state.masked_email or '未核验邮箱'})\n"
            f"• 可用余额: ${b_state.credit_balance_usd or '0.00'} USD\n"
            f"• 活跃规则: 单品 {len(pid_rules)} 条 · 性价比条件 {len(val_rules)} 条\n"
            f"• 真实下单开关: {'已开启 (LIVE)' if live_on else '关闭保护 (仅演练/提醒)'}\n"
            f"• 24h 自动限额: 已用 {used_24h} / 上限 {limit_24h} 笔"
        )

    async def _direct_probe_pid(self, pid: int) -> dict[str, Any]:
        """Probe via injected scheduler callback or directly through nodriver + domain parser."""
        if self.probe_callback is not None:
            res = await self.probe_callback(pid)
            if isinstance(res, dict):
                return res

        if self.browser is None:
            async with self.db.session() as session:
                prod = await ProductRepository(session).get_by_pid(pid)
                return prod.to_dict() if prod is not None else {"pid": pid, "stock_status": "unknown"}

        url = f"{self.dmit_base_url}/cart.php?a=add&pid={pid}&language=english"
        snap = await self.browser.fetch_page(url, priority=PRIORITY_INTERACTIVE)
        probed = classify_pid_page(pid, snap)

        cycles_dict = {k: q.to_dict() for k, q in probed.cycles.items()}
        min_annual: float | None = None
        best_cycle: str | None = None
        if probed.cycles:
            best_q = min(probed.cycles.values(), key=lambda q: q.annual_usd)
            min_annual = float(best_q.annual_usd)
            best_cycle = best_q.cycle

        name = probed.name
        region = detect_region(name or "", probed.raw_specs)
        tier = detect_line_tier(name or "", probed.raw_specs)
        hw = parse_hardware(f"{name or ''} {probed.raw_specs}")

        val_score: int | None = None
        val_grade: str | None = None
        if min_annual is not None and min_annual > 0:
            vres = score_product(
                name=name or f"DMIT PID {pid}",
                raw_specs=probed.raw_specs,
                annual_usd=Decimal(str(min_annual)),
                region_code=region,
                line_tier=tier,
                hardware=hw,
            )
            val_score = vres.value_score
            val_grade = vres.value_grade

        now_ts = int(asyncio.get_running_loop().time()) or 1
        import time as _time

        now_ts = int(_time.time())
        async with self.db.session() as session:
            prod = await ProductRepository(session).upsert_product(
                pid,
                name=name,
                is_special=True,
                stock_status=probed.state,
                region_code=region if region != "OTHER" or name else None,
                line_tier=tier if tier != "other" or name else None,
                cpu_cores=hw.cpu_cores or None,
                ram_gb=hw.ram_gb or None,
                disk_gb=hw.disk_gb or None,
                traffic_gb=hw.traffic_gb or None,
                port_gbps=hw.port_gbps or None,
                raw_specs=probed.raw_specs or None,
                cycles=cycles_dict if cycles_dict else None,
                options={
                    k: [[v, lbl] for v, lbl in opts]
                    for k, opts in probed.config_options.items()
                }
                if probed.config_options
                else None,
                min_annual_usd=min_annual,
                best_cycle=best_cycle,
                value_score=val_score,
                value_grade=val_grade,
                last_probed_at=now_ts,
                last_probe_ms=snap.elapsed_ms,
                last_in_stock_at=now_ts if probed.state == "in_stock" else None,
            )
            prod_dict = prod.to_dict()

        if self.event_bus is not None:
            await self.event_bus.publish(
                "probe.completed",
                {
                    "pid": pid,
                    "stock_status": probed.state,
                    "elapsed_ms": snap.elapsed_ms,
                    "product": prod_dict,
                },
            )
        return prod_dict

    async def _probe_and_format(
        self,
        pid: int,
    ) -> tuple[str, list[list[dict[str, str]]]]:
        info = await self._direct_probe_pid(pid)
        status = str(info.get("stock_status") or info.get("state") or "unknown")
        name = str(info.get("name") or f"DMIT PID {pid}")
        score = info.get("value_score") or 0
        grade = info.get("value_grade") or "-"
        specs = info.get("raw_specs") or "暂无规格详情"
        cycles = info.get("cycles") or {}

        lowest_order: Decimal | None = None
        cycle_lines: list[str] = []
        if isinstance(cycles, dict):
            for c_key, c_val in cycles.items():
                if isinstance(c_val, dict):
                    o_usd = c_val.get("order_usd")
                    a_usd = c_val.get("annual_usd")
                    cycle_lines.append(f"  - {c_key}: ${o_usd} USD (折年 ${a_usd})")
                    with contextlib.suppress(InvalidOperation, TypeError, ValueError):
                        dec = Decimal(str(o_usd))
                        if lowest_order is None or dec < lowest_order:
                            lowest_order = dec

        if lowest_order is None and info.get("min_annual_usd"):
            with contextlib.suppress(InvalidOperation, TypeError, ValueError):
                lowest_order = Decimal(str(info["min_annual_usd"]))

        suggested_cap = (
            str((lowest_order * Decimal("1.05")).quantize(_CENT, rounding=ROUND_HALF_UP))
            if lowest_order is not None and lowest_order > 0
            else ""
        )

        text_lines = [
            f"🔍 PID #{pid} 直连探测结果",
            f"• 型号: {name}",
            f"• 状态: {status}",
            f"• 规格: {specs}",
            f"• 性价比评分: {score} 分 ({grade})",
        ]
        if cycle_lines:
            text_lines.append("• 可选账期:\n" + "\n".join(cycle_lines))

        snipe_cb = f"snipe:{pid}:{suggested_cap}" if suggested_cap else f"snipe:{pid}"
        public_buy_url = f"https://www.dmit.io/cart.php?a=add&pid={pid}&language=english"
        keyboard: list[list[dict[str, str]]] = [
            [
                {"text": "🔔 加入盯盘", "callback_data": f"watch:{pid}"},
                {"text": "⚡ 按参考价+5%自动抢购", "callback_data": snipe_cb},
            ],
            [
                {"text": "🌐 打开购买页", "url": public_buy_url},
            ],
        ]
        return "\n".join(text_lines), keyboard

    async def _cmd_watch(self, pid: int) -> str:
        async with self.db.session() as session:
            prod_repo = ProductRepository(session)
            await prod_repo.upsert_product(pid, is_special=True, probe_tier="watchlist")
            await PidWatchRuleRepository(session).upsert_rule(
                pid,
                mode="watch_only",
                status="armed",
            )
        return f"🔔 已将特殊 PID #{pid} 加入 cart.php 高频直连补货提醒池。"

    async def _cmd_snipe(
        self,
        args: list[str],
        *,
        bot_token: str,
        chat_id: int,
        thread_id: int | None,
    ) -> dict[str, Any]:
        if not args:
            await self._send_reply(
                bot_token,
                chat_id,
                "用法: /snipe <PID> <预算USD> [账期]，例如 /snipe 186 55.00 annually",
                thread_id=thread_id,
            )
            return {"handled": True, "authorized": True, "command": "snipe_usage"}

        pid = _extract_first_pid(args[0])
        if pid is None:
            await self._send_reply(
                bot_token,
                chat_id,
                "未能识别有效的商品 PID 编号。",
                thread_id=thread_id,
            )
            return {"handled": True, "authorized": True, "command": "snipe_invalid_pid"}

        budget_str = args[1] if len(args) >= 2 else None
        cycle_arg = args[2].lower() if len(args) >= 3 and args[2].lower() in _VALID_CYCLES else None

        res = await self._execute_snipe_for_pid(
            pid,
            budget_str,
            preferred_cycle=cycle_arg,
        )
        await self._send_reply(bot_token, chat_id, res["reply"], thread_id=thread_id)
        return {
            "handled": True,
            "authorized": True,
            "command": "snipe",
            "pid": pid,
            "order_id": res.get("order_id"),
        }

    async def _execute_snipe_for_pid(
        self,
        pid: int,
        budget_str: str | None,
        *,
        preferred_cycle: str | None = None,
    ) -> dict[str, Any]:
        info = await self._direct_probe_pid(pid)
        budget_dec: Decimal | None = None

        if budget_str:
            with contextlib.suppress(InvalidOperation, ValueError):
                budget_dec = Decimal(budget_str).quantize(_CENT, rounding=ROUND_HALF_UP)

        if budget_dec is None or budget_dec <= 0:
            # Derive reference price + 5% from probed or seeded quote
            cycles = info.get("cycles") or {}
            lowest: Decimal | None = None
            if isinstance(cycles, dict):
                for q in cycles.values():
                    if isinstance(q, dict) and q.get("order_usd"):
                        with contextlib.suppress(InvalidOperation, ValueError):
                            cand = Decimal(str(q["order_usd"]))
                            if lowest is None or cand < lowest:
                                lowest = cand
            if lowest is None and info.get("min_annual_usd"):
                with contextlib.suppress(InvalidOperation, ValueError):
                    lowest = Decimal(str(info["min_annual_usd"]))
            if lowest is not None and lowest > 0:
                budget_dec = (lowest * Decimal("1.05")).quantize(
                    _CENT, rounding=ROUND_HALF_UP
                )

        if budget_dec is None or budget_dec <= 0:
            await self._cmd_watch(pid)
            return {
                "reply": (
                    f"⚠️ PID #{pid} 当前暂无公开参考报价，为防止无上限盲买已先为您加入高频补货盯盘。\n"
                    f"如需锁定抢购预算，请发送: /snipe {pid} <最高预算USD>"
                ),
                "order_id": None,
            }

        cycles_pref = (
            [preferred_cycle, "annually", "biennially", "semiannually", "quarterly"]
            if preferred_cycle
            else ["annually", "biennially", "semiannually", "quarterly"]
        )
        cycles_pref = list(dict.fromkeys(cycles_pref))

        async with self.db.session() as session:
            await ProductRepository(session).upsert_product(
                pid,
                is_special=True,
                probe_tier="snipe",
            )
            await PidWatchRuleRepository(session).upsert_rule(
                pid,
                mode="auto_buy",
                status="armed",
                max_order_usd=str(budget_dec),
                preferred_cycles=cycles_pref,
            )

        stock_status = str(info.get("stock_status") or "unknown")
        if stock_status == "in_stock" and self.checkout is not None:
            order = await self.checkout.enqueue_snipe(
                pid=pid,
                mode="auto_buy",
                trigger_source="tg_command",
                preferred_cycles=cycles_pref,
                max_order_usd=budget_dec,
            )
            if order is not None:
                inv = f"\n付款直链: {order.invoice_url}" if order.invoice_url else ""
                return {
                    "reply": (
                        f"⚡ PID #{pid} 检测到现货，已执行抢购流程！\n"
                        f"• 订单状态: {order.status}\n"
                        f"• 预算上限: ${budget_dec} USD{inv}"
                    ),
                    "order_id": order.id,
                }

        return {
            "reply": (
                f"⚡ 已激活 PID #{pid} 高频自动抢购规则 (预算硬上限 ${budget_dec} USD，当前状态: {stock_status})。"
            ),
            "order_id": None,
        }

    async def _set_global_scheduler_paused(self, paused: bool) -> None:
        if self.pause_scheduler_callback is not None:
            res = self.pause_scheduler_callback(paused)
            if asyncio.iscoroutine(res):
                await res
        else:
            async with self.db.session() as session:
                await SystemSettingsRepository(session, self.secret_manager).set_value(
                    "SCHEDULER_PAUSED",
                    "true" if paused else "false",
                    group_name="scheduler",
                    is_encrypted=False,
                )

    async def _cmd_pause(self, target_arg: str) -> str:
        if target_arg in {"monitor", "scheduler"}:
            await self._set_global_scheduler_paused(True)
            return "⏸ 已暂停全局后台自动监控轮询（已有规则完整保留；发送 /resume 即可恢复）。"

        if target_arg == "all":
            async with self.db.session() as session:
                p_repo = PidWatchRuleRepository(session)
                v_repo = ValueSnipeRuleRepository(session)
                p_rules = await p_repo.list_rules(status="armed")
                v_rules = await v_repo.list_rules(status="armed")
                for r in p_rules:
                    r.status = "paused"
                for vr in v_rules:
                    vr.status = "paused"
            await self._set_global_scheduler_paused(True)
            return f"⏸ 已紧急暂停全部自动盯盘与抢购规则（单品 {len(p_rules)} 条，性价比规则 {len(v_rules)} 条）。"

        pid = _extract_first_pid(target_arg)
        if pid is None:
            return "用法: /pause [monitor|all|<PID>]"

        async with self.db.session() as session:
            rule = await PidWatchRuleRepository(session).get_by_pid(pid)
            if rule is None:
                return f"未找到 PID #{pid} 的单品规则。"
            rule.status = "paused"
        return f"⏸ 已暂停 PID #{pid} 的监控与抢购规则。"

    async def _cmd_resume(self, target_arg: str) -> str:
        if target_arg in {"monitor", "scheduler"}:
            await self._set_global_scheduler_paused(False)
            return "▶️ 已恢复全局后台自动监控轮询。"

        if target_arg == "all":
            async with self.db.session() as session:
                p_repo = PidWatchRuleRepository(session)
                v_repo = ValueSnipeRuleRepository(session)
                p_rules = await p_repo.list_rules(status="paused")
                v_rules = await v_repo.list_rules(status="paused")
                for r in p_rules:
                    r.status = "armed"
                for vr in v_rules:
                    vr.status = "armed"
            await self._set_global_scheduler_paused(False)
            return f"▶️ 已恢复全局自动监控轮询并重激活规则（单品 {len(p_rules)} 条，性价比规则 {len(v_rules)} 条）。"

        pid = _extract_first_pid(target_arg)
        if pid is None:
            return "用法: /resume [monitor|all|<PID>]"

        async with self.db.session() as session:
            rule = await PidWatchRuleRepository(session).get_by_pid(pid)
            if rule is None:
                return f"未找到 PID #{pid} 的单品规则。"
            rule.status = "armed"
        return f"▶️ 已恢复 PID #{pid} 的监控与抢购规则。"
