"""SessionGuard: Cloudflare / login gate circuit breaker, account balance verifier, and takeover coordinator.

Implements session recovery and browser takeover for REQ-02 (AC-02.1, AC-02.2), Q-01 and DEC-02.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from pathlib import Path
import random
import sys
import time
from typing import Any, Literal

import cv2
import nodriver as uc
import numpy as np
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import Settings
from backend.core.events import AsyncEventBus
from backend.core.types import BrowserDriverAdapter
from backend.domain.parser import (
    classify_pid_page,
    parse_cart_view,
    parse_clientarea_account,
)
from backend.infra.db.engine import DatabaseManager
from backend.infra.db.models import BrowserSessionStateModel
from backend.infra.db.repositories import (
    BrowserSessionRepository,
    EventRepository,
    ProductRepository,
)

logger = logging.getLogger(__name__)

NOVNC_EMBED_URL = (
    "/api/v1/browser/novnc/vnc.html?autoconnect=true&resize=scale"
    "&path=api/v1/browser/novnc/websockify"
)

DEFAULT_RECOVERY_SCHEDULE_S: tuple[float, ...] = (10.0, 60.0, 180.0, 300.0, 600.0)


def _platform_name() -> str:
    return "windows" if sys.platform.startswith("win") else "linux"


def _format_exception(exc: BaseException) -> str:
    detail = str(exc).strip()
    exc_name = type(exc).__name__
    if not detail:
        return exc_name
    if detail.startswith(exc_name):
        return detail
    return f"{exc_name}: {detail}"


class SessionGuard:
    """Monitors browser session health, immediately trips polling circuit breaker on gates, and coordinates recovery."""

    def __init__(
        self,
        db: DatabaseManager,
        browser: BrowserDriverAdapter,
        event_bus: AsyncEventBus,
        settings: Settings,
        *,
        recovery_schedule_s: tuple[float, ...] = DEFAULT_RECOVERY_SCHEDULE_S,
        alert_after_strikes: int = 2,
        cf_checkbox_template_path: str = "data/cf_checkbox.png",
        cf_checkbox_threshold: float = 0.80,
        cf_checkbox_initial_delay_s: float = 1.5,
        cf_checkbox_poll_interval_s: float = 1.0,
        cf_checkbox_max_attempts: int = 8,
    ) -> None:
        self.db = db
        self.browser = browser
        self.event_bus = event_bus
        self.settings = settings
        self.recovery_schedule_s: tuple[float, ...] = (
            tuple(float(x) for x in recovery_schedule_s)
            if recovery_schedule_s
            else DEFAULT_RECOVERY_SCHEDULE_S
        )
        self.alert_after_strikes: int = max(1, int(alert_after_strikes))
        self.cf_checkbox_template_path: str = cf_checkbox_template_path
        self.cf_checkbox_threshold: float = float(cf_checkbox_threshold)
        self.cf_checkbox_initial_delay_s: float = max(0.0, float(cf_checkbox_initial_delay_s))
        self.cf_checkbox_poll_interval_s: float = max(0.2, float(cf_checkbox_poll_interval_s))
        self.cf_checkbox_max_attempts: int = max(1, int(cf_checkbox_max_attempts))

        self._circuit_open: bool = False
        self._health_status: str = "unconfigured"
        self._scheduler: Any = None

        self._running: bool = False
        self._recovery_attempt: int = 0
        self._gate_strike_count: int = 0
        self._gate_silent_cooldown: bool = False
        self._gate_alert_emitted: bool = False
        self._next_auto_recovery_at: float | None = None
        self._recovery_wake = asyncio.Event()
        self._recovery_task: asyncio.Task[None] | None = None
        self._verify_lock = asyncio.Lock()

    def attach_scheduler(self, scheduler: Any) -> None:
        self._scheduler = scheduler

    @property
    def is_circuit_open(self) -> bool:
        return self._circuit_open

    @property
    def health_status(self) -> str:
        return self._health_status

    @property
    def recovery_attempt(self) -> int:
        return self._recovery_attempt

    @property
    def gate_strike_count(self) -> int:
        return self._gate_strike_count

    @property
    def gate_silent_cooldown(self) -> bool:
        return self._gate_silent_cooldown

    @property
    def next_auto_recovery_at(self) -> int | None:
        if not self._circuit_open or self._next_auto_recovery_at is None:
            return None
        return int(self._next_auto_recovery_at)

    def _schedule_next_recovery(self, *, advance_attempt: bool = False) -> int:
        if advance_attempt:
            self._recovery_attempt += 1
        idx = min(self._recovery_attempt, len(self.recovery_schedule_s) - 1)
        base_delay = max(0.01, float(self.recovery_schedule_s[idx]))
        # Keep the 1st short passive cooldown strictly at its configured duration (e.g. 10s);
        # apply ±10% jitter only on subsequent exponential backoff attempts.
        jitter = (
            random.uniform(0.9, 1.1)
            if (self._recovery_attempt >= 1 and base_delay >= 5.0)
            else 1.0
        )
        effective_delay = base_delay * jitter
        self._next_auto_recovery_at = time.time() + effective_delay
        self._recovery_wake.set()
        return max(1, int(round(effective_delay)))

    def _clear_recovery_schedule(self) -> None:
        self._recovery_attempt = 0
        self._gate_strike_count = 0
        self._gate_silent_cooldown = False
        self._gate_alert_emitted = False
        self._next_auto_recovery_at = None

    @staticmethod
    def _match_checkbox_sync(
        png_bytes: bytes,
        template_path: str,
        threshold: float = 0.80,
    ) -> tuple[float, float, float, float] | None:
        """Run multi-scale grayscale (+ inverted-theme) OpenCV matching; return (cx, cy, score, scale) or None."""
        img_arr = np.frombuffer(png_bytes, dtype=np.uint8)
        screen = cv2.imdecode(img_arr, cv2.IMREAD_GRAYSCALE)
        template = cv2.imread(template_path, cv2.IMREAD_GRAYSCALE)
        if screen is None or template is None:
            return None

        sh, sw = screen.shape[:2]
        th, tw = template.shape[:2]

        # Cover 1x Xvfb (~0.45x-0.55x of a 2x Windows template) through high-DPI scales
        scales = (
            0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75,
            0.80, 0.85, 0.90, 0.95, 1.00, 1.05, 1.10, 1.15, 1.20,
        )

        best_score = -1.0
        best_match: tuple[float, float, float, float] | None = None

        for scale in scales:
            rw = max(1, int(round(tw * scale)))
            rh = max(1, int(round(th * scale)))
            if rw < 12 or rh < 12 or rh > sh or rw > sw:
                continue

            if scale == 1.0:
                resized = template
            else:
                interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
                resized = cv2.resize(template, (rw, rh), interpolation=interp)

            res = cv2.matchTemplate(screen, resized, cv2.TM_CCOEFF_NORMED)
            min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(res)

            # TM_CCOEFF_NORMED(I, 255 - T) == -TM_CCOEFF_NORMED(I, T),
            # so -min_val naturally handles light/dark theme inversion.
            if max_val >= -min_val:
                score, loc = float(max_val), max_loc
            else:
                score, loc = float(-min_val), min_loc

            if score > best_score:
                best_score = score
                cx = loc[0] + rw / 2.0
                cy = loc[1] + rh / 2.0
                best_match = (cx, cy, score, scale)

        if best_match is None or best_score < threshold:
            logger.debug(
                "CF checkbox best multi-scale score=%.3f below threshold=%.2f",
                best_score,
                threshold,
            )
            return None

        return best_match

    async def _try_solve_cf_checkbox(self) -> bool:
        """Poll viewport via CDP until Turnstile checkbox renders, locate with OpenCV, and click it."""
        template_path = self.cf_checkbox_template_path
        if not Path(template_path).is_file():
            logger.debug("CF checkbox template not found at %s; skipping auto-click", template_path)
            return False

        async def _solve_task(ctx: Any) -> dict[str, Any]:
            tab = ctx.tab
            dpr = float(await ctx.evaluate("window.devicePixelRatio || 1") or 1.0)

            if self.cf_checkbox_initial_delay_s > 0:
                await asyncio.sleep(self.cf_checkbox_initial_delay_s)

            matched: tuple[float, float, float, float] | None = None
            for attempt in range(1, self.cf_checkbox_max_attempts + 1):
                b64_data = await tab.send(uc.cdp.page.capture_screenshot(format_="png"))
                png_bytes = base64.b64decode(b64_data)

                matched = await asyncio.to_thread(
                    self._match_checkbox_sync,
                    png_bytes,
                    template_path,
                    self.cf_checkbox_threshold,
                )
                if matched:
                    break
                if attempt < self.cf_checkbox_max_attempts:
                    await asyncio.sleep(self.cf_checkbox_poll_interval_s)

            if not matched:
                logger.info(
                    "CF checkbox template not matched after %d attempts (dpr=%.2f)",
                    self.cf_checkbox_max_attempts,
                    dpr,
                )
                return {"clicked": False}

            px_x, px_y, score, scale = matched
            target_x = (px_x / dpr) + random.uniform(-3.0, 3.0)
            target_y = (px_y / dpr) + random.uniform(-3.0, 3.0)

            logger.info(
                "Matched CF checkbox (score=%.3f, scale=%.2fx, dpr=%.2f) at (%.1f, %.1f); clicking...",
                score,
                scale,
                dpr,
                target_x,
                target_y,
            )
            await tab.mouse_move(target_x, target_y, steps=random.randint(8, 15))
            await asyncio.sleep(random.uniform(0.08, 0.2))
            await tab.mouse_click(target_x, target_y)

            # Wait for Cloudflare Turnstile verification & redirect
            await asyncio.sleep(4.0)
            return {"clicked": True}

        try:
            res = await self.browser.run_exclusive_checkout(_solve_task)
            return bool(res.get("clicked"))
        except Exception:
            logger.warning("OpenCV CF checkbox auto-click failed", exc_info=True)
            return False

    async def start(self) -> None:
        """Start the background timer for session checks after cooldown."""
        if self._running:
            return
        await self.sync_from_db()
        self._running = True
        if (
            self._circuit_open
            and self._health_status in {"cooldown_retrying", "challenge_gated", "proxy_error"}
            and self._next_auto_recovery_at is None
        ):
            self._schedule_next_recovery(advance_attempt=False)
        self._recovery_task = asyncio.create_task(
            self._auto_recovery_loop(),
            name="dmit-session-guard-auto-recovery",
        )

    async def stop(self) -> None:
        """Stop background cooldown auto-recovery task cleanly."""
        self._running = False
        self._recovery_wake.set()
        task = self._recovery_task
        self._recovery_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def notify_scheduler_resumed(self) -> None:
        """Wake background cooldown recovery timer after manual scheduler pause is cleared."""
        if (
            self._running
            and self._circuit_open
            and self._health_status in {"cooldown_retrying", "challenge_gated", "proxy_error"}
        ):
            if self._next_auto_recovery_at is None:
                self._schedule_next_recovery(advance_attempt=False)
            else:
                self._recovery_wake.set()

    async def _auto_recovery_loop(self) -> None:
        while self._running:
            try:
                user_paused = bool(
                    self._scheduler is not None
                    and getattr(self._scheduler, "user_paused", False)
                )
                if (
                    user_paused
                    or not self._circuit_open
                    or self._health_status not in {"cooldown_retrying", "challenge_gated", "proxy_error"}
                    or self._next_auto_recovery_at is None
                ):
                    self._recovery_wake.clear()
                    user_paused = bool(
                        self._scheduler is not None
                        and getattr(self._scheduler, "user_paused", False)
                    )
                    if (
                        user_paused
                        or not self._circuit_open
                        or self._health_status not in {"cooldown_retrying", "challenge_gated", "proxy_error"}
                        or self._next_auto_recovery_at is None
                    ):
                        await self._recovery_wake.wait()
                    continue

                remaining = self._next_auto_recovery_at - time.time()
                if remaining > 0.0:
                    self._recovery_wake.clear()
                    try:
                        await asyncio.wait_for(
                            self._recovery_wake.wait(),
                            timeout=remaining,
                        )
                    except TimeoutError:
                        pass
                    continue

                if (
                    self._running
                    and self._circuit_open
                    and not bool(
                        self._scheduler is not None
                        and getattr(self._scheduler, "user_paused", False)
                    )
                ):
                    logger.info(
                        "Gate cooldown elapsed (attempt #%d); performing passive auto-recovery check",
                        self._recovery_attempt + 1,
                    )
                    await self.verify_and_recover(auto_probe=True)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Unhandled error in SessionGuard auto-recovery loop")
                await asyncio.sleep(5.0)

    def format_browser_status(self, state: BrowserSessionStateModel) -> dict[str, Any]:
        """Format BrowserSessionStateModel into frontend `BrowserStatus` DTO."""
        try:
            gateways = json.loads(state.available_gateways_json or "[]")
            if not isinstance(gateways, list):
                gateways = []
        except Exception:
            gateways = []

        novnc_available = bool(
            sys.platform.startswith("linux") and self.settings.LINUX_ENABLE_NOVNC
        )
        return {
            "health_status": state.health_status,
            "masked_email": state.masked_email or None,
            "credit_balance_usd": state.credit_balance_usd,
            "cart_item_count": int(state.cart_item_count or 0),
            "available_gateways": gateways,
            "last_verified_at": state.last_verified_at,
            "last_gate_ray_id": state.last_gate_ray_id or None,
            "last_error_message": state.last_error_message or None,
            "platform": _platform_name(),
            "novnc_available": novnc_available,
            "auto_recovery_enabled": self._running,
            "recovery_attempt": self._recovery_attempt if self._circuit_open else 0,
            "gate_silent_cooldown": bool(
                self._circuit_open
                and (self._gate_silent_cooldown or state.health_status == "cooldown_retrying")
            ),
            "gate_strike_count": self._gate_strike_count if self._circuit_open else 0,
            "next_auto_recovery_at": self.next_auto_recovery_at,
        }

    async def sync_from_db(self) -> dict[str, Any]:
        async with self.db.session() as session:
            state = await BrowserSessionRepository(session).get_state()
            self._health_status = state.health_status
            self._circuit_open = state.health_status in {
                "cooldown_retrying",
                "challenge_gated",
                "proxy_error",
            }
            if state.health_status == "cooldown_retrying":
                self._gate_silent_cooldown = True
                self._gate_strike_count = max(1, self._gate_strike_count)
            elif state.health_status == "challenge_gated":
                self._gate_silent_cooldown = False
                self._gate_strike_count = max(self.alert_after_strikes, self._gate_strike_count)
            return self.format_browser_status(state)

    async def get_status(self, session: AsyncSession | None = None) -> dict[str, Any]:
        if session is not None:
            state = await BrowserSessionRepository(session).get_state()
            self._health_status = state.health_status
            return self.format_browser_status(state)
        async with self.db.session() as sess:
            state = await BrowserSessionRepository(sess).get_state()
            self._health_status = state.health_status
            return self.format_browser_status(state)

    async def trip_gate(
        self,
        *,
        status: Literal["challenge_gated", "login_expired", "proxy_error"] = "challenge_gated",
        gate_reason: str = "",
        cf_ray: str = "",
        pid: int | None = None,
        url: str = "",
        channels: tuple[str, ...] = ("telegram", "bark", "webhook"),
        from_auto_probe: bool = False,
    ) -> dict[str, Any]:
        """Trip the polling circuit breaker on 1st gated response.

        2-Strike Policy:
        - Strike 1 (`status == 'challenge_gated'` and `strike < alert_after_strikes`):
          Silently pause polling (`health_status = 'cooldown_retrying'`, `gate_silent_cooldown = True`)
          and wait exact `10s` WITHOUT emitting any `gate_alert` event or external notification.
        - Strike 2+ (10s re-verify or subsequent check still gated):
          Transition to `challenge_gated`, emit critical `gate_alert` + notifications once per episode,
          and escalate exponential backoff (`60s -> 180s -> 300s -> 600s`).
        """
        # Flip in-memory circuit breaker synchronously BEFORE awaiting DB so 0 extra probes fire!
        was_circuit_open = self._circuit_open
        self._circuit_open = True

        if status == "challenge_gated":
            self._gate_strike_count += 1
            is_silent_first_strike = self._gate_strike_count < self.alert_after_strikes
            effective_status = (
                "cooldown_retrying" if is_silent_first_strike else "challenge_gated"
            )
            self._gate_silent_cooldown = is_silent_first_strike
            self._health_status = effective_status
            if not was_circuit_open or is_silent_first_strike:
                self._recovery_attempt = 0
                cooldown_s = self._schedule_next_recovery(advance_attempt=False)
            else:
                cooldown_s = self._schedule_next_recovery(
                    advance_attempt=(from_auto_probe or self._gate_strike_count >= self.alert_after_strikes)
                )
        elif status == "proxy_error":
            self._gate_strike_count += 1
            is_silent_first_strike = False
            effective_status = "proxy_error"
            self._gate_silent_cooldown = False
            self._health_status = "proxy_error"
            if not was_circuit_open:
                self._recovery_attempt = 0
                cooldown_s = self._schedule_next_recovery(advance_attempt=False)
            else:
                cooldown_s = self._schedule_next_recovery(advance_attempt=from_auto_probe)
        else:
            is_silent_first_strike = False
            effective_status = status
            self._clear_recovery_schedule()
            self._health_status = status
            cooldown_s = 0

        if self._scheduler is not None and hasattr(self._scheduler, "pause_for_gate"):
            self._scheduler.pause_for_gate(gate_reason or effective_status)

        now = int(time.time())
        evt_dict: dict[str, Any] | None = None

        base_error_msg = gate_reason or f"Triggered {status}"
        if is_silent_first_strike:
            error_summary = (
                f"首次触发短时门禁（{base_error_msg}），已静默暂停轮询并将在 {cooldown_s}s 后自动重验（未触发告警）"
            )[:500]
        elif effective_status in {"challenge_gated", "proxy_error"} and cooldown_s > 0:
            error_summary = (
                f"{base_error_msg}（二次确认仍受阻，冷却约 {cooldown_s}s 后将继续自动低频探活）"
            )[:500]
        else:
            error_summary = base_error_msg[:500]

        should_emit_alert = (not is_silent_first_strike) and (not self._gate_alert_emitted)

        async with self.db.session() as session:
            b_repo = BrowserSessionRepository(session)
            update_kwargs: dict[str, Any] = {
                "health_status": effective_status,
                "last_error_message": error_summary,
            }
            if cf_ray:
                update_kwargs["last_gate_ray_id"] = cf_ray
            updated = await b_repo.update_state(**update_kwargs)
            browser_dto = self.format_browser_status(updated)

            if should_emit_alert:
                self._gate_alert_emitted = True
                if effective_status == "challenge_gated":
                    title = "触发安全验证门禁，已紧急熔断自动轮询"
                    ray_note = f" (Ray ID: {cf_ray})" if cf_ray else ""
                    pid_note = f" [探测 PID #{pid}]" if pid else ""
                    msg = (
                        f"检测到 DMIT 安全挑战持续拦截{pid_note}{ray_note}（首次静默冷却 10s 二次确认仍受阻）：{gate_reason or 'HTTP 403/503 Challenge'}。"
                        "系统已暂停全部自动探测队列（后台将继续 60s~600s 指数退避自动探活；若需人工验证，请打开可见浏览器/noVNC 完成后点击「恢复检测」）。"
                    )
                elif effective_status == "login_expired":
                    title = "DMIT 登录态已过期，请重新登录"
                    msg = (
                        f"访问受保护页面时发现 DMIT 会话未登录或已失效（{gate_reason or 'login_required'}）。"
                        "请在持久化浏览器窗口完成登录后执行「恢复检测」。"
                    )
                else:
                    title = "浏览器出站代理异常，已暂停自动探测"
                    msg = f"浏览器代理或网络异常：{gate_reason}"

                fk_safe_pid: int | None = None
                if pid is not None and (await ProductRepository(session).get_by_pid(pid)) is not None:
                    fk_safe_pid = pid

                evt_repo = EventRepository(session)
                evt = await evt_repo.create_event(
                    kind="gate_alert",
                    severity="critical",
                    pid=fk_safe_pid,
                    title=title,
                    message=msg,
                    action_url=url or f"{self.settings.DMIT_BASE_URL}/clientarea.php",
                    channels=list(channels),
                    ts=now,
                )
                evt_dict = evt.to_dict(include_deliveries=True)

        await self.event_bus.publish(
            "browser.health_changed",
            {"browser": browser_dto, **browser_dto},
        )
        if evt_dict is not None:
            await self.event_bus.publish(
                "event.created",
                {"event": evt_dict, **evt_dict},
            )

        return browser_dto

    async def _inspect_via_page_fetch(self) -> dict[str, Any]:
        """Fallback account inspection using `browser.fetch_page` + pure domain parsers."""
        base = self.settings.DMIT_BASE_URL.rstrip("/")
        details_url = f"{base}/clientarea.php?action=details&language=english"
        snap = await self.browser.fetch_page(details_url, priority=1)

        probe_check = classify_pid_page(0, snap)
        if probe_check.state == "gated":
            return {
                "health_status": "challenge_gated",
                "logged_in": False,
                "masked_email": "",
                "credit_balance_usd": None,
                "cart_item_count": 0,
                "available_gateways": [],
                "cf_ray": probe_check.cf_ray or snap.cf_ray,
                "gate_reason": probe_check.gate_reason,
            }

        acct = parse_clientarea_account(snap.html)
        if acct.is_gated:
            return {
                "health_status": "challenge_gated",
                "logged_in": False,
                "masked_email": "",
                "credit_balance_usd": None,
                "cart_item_count": 0,
                "available_gateways": [],
                "cf_ray": snap.cf_ray,
                "gate_reason": "clientarea_gated",
            }
        if not acct.is_logged_in:
            return {
                "health_status": "login_expired",
                "logged_in": False,
                "masked_email": "",
                "credit_balance_usd": None,
                "cart_item_count": 0,
                "available_gateways": [],
                "cf_ray": snap.cf_ray,
            }

        cart_count = acct.cart_item_count
        try:
            cart_snap = await self.browser.fetch_page(
                f"{base}/cart.php?a=view&language=english",
                priority=1,
            )
            parsed_cart = parse_cart_view(cart_snap.html)
            cart_count = parsed_cart.total_quantity
        except Exception:
            logger.debug("Optional cart inspection failed during verify", exc_info=True)

        return {
            "health_status": "healthy",
            "logged_in": True,
            "masked_email": acct.masked_email or "",
            "credit_balance_usd": (
                str(acct.credit_balance_usd) if acct.credit_balance_usd is not None else None
            ),
            "cart_item_count": cart_count,
            "cf_ray": snap.cf_ray,
        }

    async def verify_and_recover(self, *, auto_probe: bool = False) -> dict[str, Any]:
        """Actively verify DMIT clientarea session & balance; clear gate circuit breaker when healthy (AC-02.2)."""
        async with self._verify_lock:
            now = int(time.time())
            try:
                inspected = await self.browser.inspect_account()
                if not isinstance(inspected, dict) or "health_status" not in inspected:
                    inspected = await self._inspect_via_page_fetch()
            except Exception as exc:
                logger.warning(
                    "inspect_account failed, falling back / marking error: %s",
                    _format_exception(exc),
                )
                try:
                    inspected = await self._inspect_via_page_fetch()
                except Exception as inner_exc:
                    return await self.trip_gate(
                        status="proxy_error",
                        gate_reason=_format_exception(inner_exc)[:300],
                        from_auto_probe=auto_probe,
                    )

            status = str(inspected.get("health_status") or "unconfigured")
            cf_ray = str(inspected.get("cf_ray") or "")

            if status == "challenge_gated":
                clicked = await self._try_solve_cf_checkbox()
                if clicked:
                    try:
                        inspected = await self.browser.inspect_account()
                        if not isinstance(inspected, dict) or "health_status" not in inspected:
                            inspected = await self._inspect_via_page_fetch()
                        status = str(inspected.get("health_status") or "unconfigured")
                        cf_ray = str(inspected.get("cf_ray") or "")
                    except Exception:
                        logger.warning("Post-click inspect_account failed", exc_info=True)

            if status == "challenge_gated":
                return await self.trip_gate(
                    status="challenge_gated",
                    gate_reason=str(
                        inspected.get("gate_reason")
                        or ("冷却探活仍检测到门禁阻拦，继续退避等待" if auto_probe else "人工验证尚未完成，仍检测到门禁页面")
                    ),
                    cf_ray=cf_ray,
                    from_auto_probe=auto_probe,
                )

            if status == "login_expired" or not bool(inspected.get("logged_in", status == "healthy")):
                # Cloudflare gate is cleared! Resume public PID stock polling while noting WHMCS login is needed for auto-checkout.
                had_emitted_alert = self._gate_alert_emitted
                self._circuit_open = False
                self._health_status = "login_expired"
                self._clear_recovery_schedule()
                if self._scheduler is not None and hasattr(self._scheduler, "resume_from_gate"):
                    self._scheduler.resume_from_gate()

                evt_dict_unauth: dict[str, Any] | None = None
                async with self.db.session() as session:
                    b_repo = BrowserSessionRepository(session)
                    updated = await b_repo.update_state(
                        health_status="login_expired",
                        masked_email="",
                        last_verified_at=now,
                        last_gate_ray_id="",
                        last_error_message="Cloudflare 安全验证已通过（库存探测正常）；自动结账前请在可见浏览器窗口登录 DMIT 账号",
                    )
                    browser_dto = self.format_browser_status(updated)
                    if had_emitted_alert:
                        evt_unauth = await EventRepository(session).create_event(
                            kind="system",
                            severity="success",
                            title=(
                                "短时门禁冷却结束，已自动探活恢复盯盘调度"
                                if auto_probe
                                else "浏览器安全门禁已解除，已恢复自动盯盘调度"
                            ),
                            message="低频探活确认 Cloudflare 临时阻拦已自然解除，公开库存盯盘轮询已自动恢复（如需自动锁单请登录 DMIT 账号）。",
                            action_url=f"{self.settings.DMIT_BASE_URL}/clientarea.php",
                            ts=now,
                        )
                        evt_dict_unauth = evt_unauth.to_dict(include_deliveries=True)

                await self.event_bus.publish(
                    "browser.health_changed",
                    {"browser": browser_dto, **browser_dto},
                )
                if evt_dict_unauth is not None:
                    await self.event_bus.publish(
                        "event.created",
                        {"event": evt_dict_unauth, **evt_dict_unauth},
                    )
                return browser_dto

            # Healthy & logged-in! Recover circuit breaker and resume scheduler.
            had_emitted_alert = self._gate_alert_emitted or self._health_status in {
                "challenge_gated",
                "login_expired",
                "proxy_error",
            }
            self._circuit_open = False
            self._health_status = "healthy"
            self._clear_recovery_schedule()
            if self._scheduler is not None and hasattr(self._scheduler, "resume_from_gate"):
                self._scheduler.resume_from_gate()

            credit_val = inspected.get("credit_balance_usd")
            credit_str = str(credit_val) if credit_val is not None and str(credit_val) != "" else None
            masked_email = str(inspected.get("masked_email") or "")
            cart_count = int(inspected.get("cart_item_count") or 0)
            gateways = inspected.get("available_gateways")

            evt_dict: dict[str, Any] | None = None
            async with self.db.session() as session:
                b_repo = BrowserSessionRepository(session)
                update_fields: dict[str, Any] = {
                    "health_status": "healthy",
                    "masked_email": masked_email,
                    "credit_balance_usd": credit_str,
                    "cart_item_count": cart_count,
                    "last_verified_at": now,
                    "last_gate_ray_id": "",
                    "last_error_message": "",
                }
                if isinstance(gateways, list):
                    update_fields["available_gateways"] = gateways
                updated = await b_repo.update_state(**update_fields)
                browser_dto = self.format_browser_status(updated)

                if had_emitted_alert:
                    evt = await EventRepository(session).create_event(
                        kind="system",
                        severity="success",
                        title=(
                            "短时门禁冷却结束，已自动探活恢复盯盘调度"
                            if auto_probe
                            else "浏览器会话验证通过，已恢复自动盯盘调度"
                        ),
                        message=(
                            f"已确认登录账户 {masked_email or 'DMIT User'}"
                            + (f"，可用余额 USD {credit_str}" if credit_str else "")
                            + "，所有监控与抢购任务已自动恢复。"
                        ),
                        action_url=f"{self.settings.DMIT_BASE_URL}/clientarea.php",
                        ts=now,
                    )
                    evt_dict = evt.to_dict(include_deliveries=True)

            await self.event_bus.publish(
                "browser.health_changed",
                {"browser": browser_dto, **browser_dto},
            )
            if evt_dict is not None:
                await self.event_bus.publish(
                    "event.created",
                    {"event": evt_dict, **evt_dict},
                )

            return browser_dto

    async def open_takeover(self, target_url: str | None = None) -> dict[str, Any]:
        """Surface persistent browser locally on Windows or return authenticated noVNC canvas URL on Linux."""
        resolved_target = (
            target_url.strip()
            if target_url and target_url.strip()
            else f"{self.settings.DMIT_BASE_URL}/clientarea.php"
        )
        raw_mode = await self.browser.open_visible_takeover(resolved_target)
        if raw_mode == "novnc" or (
            sys.platform.startswith("linux") and self.settings.LINUX_ENABLE_NOVNC
        ):
            return {
                "mode": "novnc",
                "novnc_url": NOVNC_EMBED_URL,
                "target_url": resolved_target,
                "message": "已在远程虚拟桌面打开目标页面，请在受保护的 noVNC 窗口内手动完成验证或登录",
            }
        return {
            "mode": "local",
            "novnc_url": None,
            "target_url": resolved_target,
            "message": "已在宿主机前置唤起持久化浏览器窗口，请手动完成登录或验证后点击「立即验证恢复」",
        }