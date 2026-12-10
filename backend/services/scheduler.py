"""TieredScheduler, FrontierExplorer, and AnnouncementExtractor (REQ-03 ~ REQ-06, REQ-08).

Key guarantees:
- 100% of DMIT requests go through `BrowserDriverAdapter` (`nodriver`), zero `httpx`/`requests` to `dmit.io`.
- ±20% cycle jitter + 1.5~3.5s random inter-PID backoff (configurable scale for deterministic tests).
- Critical Polling Bridge (AC-04.1, AC-04.2, AC-08.2): special PIDs with armed single-PID rules OR
  matching armed `ValueSnipeRule` candidates automatically enter direct `cart.php?a=add&pid=<PID>` polling.
- Public `/pages/pricing` catalog sync NEVER overwrites `is_special` direct-probe status (AC-03.3).
- Immediate circuit-breaker halt on `gated` response (0 extra probes while gated, AC-02.1).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import json
import logging
import random
import time
from typing import Any

from bs4 import BeautifulSoup
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import Settings
from backend.core.events import AsyncEventBus
from backend.core.security import SecretManager
from backend.core.types import BrowserDriverAdapter, RawPageSnapshot
from backend.domain.matcher import (
    evaluate_value_rule,
    match_pid_rule,
    product_is_candidate_for_value_rule,
)
from backend.domain.parser import (
    classify_pid_page,
    extract_pids_from_announcement,
)
from backend.domain.types import HardwareSpecs
from backend.domain.valuation import score_product
from backend.infra.db.engine import DatabaseManager
from backend.infra.db.models import PidWatchRuleModel, ProductModel, ValueSnipeRuleModel
from backend.infra.db.repositories import (
    EventRepository,
    FrontierStateRepository,
    PidWatchRuleRepository,
    ProductRepository,
    SystemSettingsRepository,
    ValueSnipeRuleRepository,
)
from backend.services.session_guard import SessionGuard

logger = logging.getLogger(__name__)

PRIORITY_MANUAL_PROBE = 1
PRIORITY_FRONTIER_FAST = 4
PRIORITY_SNIPE_POLL = 5
PRIORITY_FRONTIER_POLL = 10
PRIORITY_WATCHLIST_POLL = 12
PRIORITY_CATALOG_POLL = 20

DEFAULT_MIN_PROBE_GAP_RANGE_S: tuple[float, float] = (4.5, 8.5)
DEFAULT_SNIPE_SLICE_MAX_PIDS = 2
DEFAULT_FRONTIER_FAST_HEAD_PIDS = 1
DEFAULT_FRONTIER_FAST_HEAD_POOL_SIZE = 3
DEFAULT_FRONTIER_FAST_ROLLING_PIDS = 1
DEFAULT_SPECIAL_LOW_SLICE_PIDS = 1
DEFAULT_REGULAR_IDLE_SLICE_PIDS = 1

PROBE_LANE_LABELS: dict[str, str] = {
    "fast_rule": "重点高频监控",
    "fast_frontier": "前哨空号嗅探",
    "manual": "手动即时探测",
    "special_low": "特殊款低频巡航",
    "regular_low": "日常款闲时巡航",
    "announcement": "官方公告提取",
}


def resolve_lane_label(lane: str) -> str:
    """Resolve human-readable Chinese badge label for a scheduler probe lane."""
    return PROBE_LANE_LABELS.get(lane, PROBE_LANE_LABELS["manual"])

SnipeDispatcher = Callable[..., Awaitable[Any]]


def compute_jittered_interval(
    base_seconds: float,
    *,
    jitter_ratio: float = 0.20,
    rng: random.Random | None = None,
) -> float:
    """Return a randomized polling interval uniformly distributed in `[0.8x, 1.2x]` (AC-06.1)."""
    gen = rng or random
    low = base_seconds * (1.0 - jitter_ratio)
    high = base_seconds * (1.0 + jitter_ratio)
    return gen.uniform(low, high)


def compute_inter_pid_delay(
    *,
    min_s: float = 4.5,
    max_s: float = 8.5,
    backoff_scale: float = 1.0,
    rng: random.Random | None = None,
) -> float:
    """Return random delay between adjacent PIDs in the same polling batch (4.5~8.5s default)."""
    if backoff_scale <= 0.0:
        return 0.0
    gen = rng or random
    return gen.uniform(min_s, max_s) * backoff_scale


@dataclass(slots=True, frozen=True)
class PollingPlan:
    snipe_pids: list[int]
    watchlist_pids: list[int]
    regular_pids: list[int] = field(default_factory=list)
    in_stock_special_count: int = 0


class FrontierExplorer:
    """Forward sequential PID sniffer (`max_known_valid_pid + 1..N`) and manual range scanner (`Q-02`, `AC-05.1`)."""

    def __init__(self, scheduler: TieredScheduler) -> None:
        self.scheduler = scheduler
        self.scanning: bool = False
        self.queued_pids: list[int] = []
        self.recent_scans: deque[dict[str, Any]] = deque(maxlen=60)
        self._scan_lock = asyncio.Lock()
        self._head_offset: int = 0
        self._rolling_offset: int = 0

    async def get_status_dto(self, session: AsyncSession | None = None) -> dict[str, Any]:
        async def _load(sess: AsyncSession) -> dict[str, Any]:
            f_repo = FrontierStateRepository(sess)
            state = await f_repo.get_state()
            secret_mgr = SecretManager.from_settings(self.scheduler.settings)
            s_repo = SystemSettingsRepository(sess, secret_mgr)
            enabled = await s_repo.get_bool(
                "ENABLE_FRONTIER_EXPLORER",
                self.scheduler.settings.ENABLE_FRONTIER_EXPLORER,
            )
            window_size = await s_repo.get_int(
                "FRONTIER_WINDOW_SIZE",
                state.frontier_window_size or self.scheduler.settings.FRONTIER_WINDOW_SIZE,
            )
            raw_dict = state.to_dict()
            empty_map = raw_dict.get("probed_empty_pids", {})
            return {
                "max_known_valid_pid": state.max_known_valid_pid,
                "frontier_window_size": window_size,
                "cursor_pid": state.cursor_pid,
                "last_frontier_scan_at": state.last_frontier_scan_at,
                "enable_frontier_explorer": enabled,
                "enabled": enabled,
                "scanning": self.scanning,
                "queued_pids": list(self.queued_pids),
                "recent_scans": list(self.recent_scans),
                "probed_empty_pids": empty_map,
                "probe_timestamps": empty_map,
            }

        if session is not None:
            return await _load(session)
        async with self.scheduler.db.session() as sess:
            return await _load(sess)

    async def explore_window(self) -> dict[str, Any]:
        """Probe `[max_known_valid_pid + 1 .. max_known_valid_pid + window_size]` for pre-created or hidden PIDs."""
        if self.scheduler.paused:
            return {"skipped": True, "reason": "paused"}

        async with self.scheduler.db.session() as session:
            secret_mgr = SecretManager.from_settings(self.scheduler.settings)
            s_repo = SystemSettingsRepository(session, secret_mgr)
            enabled = await s_repo.get_bool(
                "ENABLE_FRONTIER_EXPLORER",
                self.scheduler.settings.ENABLE_FRONTIER_EXPLORER,
            )
            if not enabled:
                return {"skipped": True, "reason": "disabled"}

            f_repo = FrontierStateRepository(session)
            f_state = await f_repo.get_state()
            window_size = await s_repo.get_int(
                "FRONTIER_WINDOW_SIZE",
                f_state.frontier_window_size or self.scheduler.settings.FRONTIER_WINDOW_SIZE,
            )
            start_pid = f_state.max_known_valid_pid + 1
            end_pid = f_state.max_known_valid_pid + max(1, min(200, window_size))

        return await self._execute_pid_range(
            list(range(start_pid, end_pid + 1)),
            priority=PRIORITY_FRONTIER_POLL,
            respect_pause=True,
        )

    async def explore_fast_slice(
        self,
        *,
        head_count: int = DEFAULT_FRONTIER_FAST_HEAD_PIDS,
        head_pool_size: int = DEFAULT_FRONTIER_FAST_HEAD_POOL_SIZE,
        rolling_count: int = DEFAULT_FRONTIER_FAST_ROLLING_PIDS,
    ) -> dict[str, Any]:
        """High-priority Fast-Lane care for unallocated future PIDs (`#max_valid+1 .. +window`).

        Every Fast-Lane cycle probes a gentle bounded slice (default <= 2 requests):
        1) Hot Frontier Head (`head_count` PIDs rotating across `max_valid+1 .. +head_pool_size`), PLUS
        2) Rolling Window Slice (`rolling_count` PIDs rotating across the remaining window),
        keeping per-tick request count tiny while guaranteeing top sniffing cadence on uncreated PIDs.
        """
        if self.scheduler.paused:
            return {"skipped": True, "reason": "paused"}

        async with self.scheduler.db.session() as session:
            secret_mgr = SecretManager.from_settings(self.scheduler.settings)
            s_repo = SystemSettingsRepository(session, secret_mgr)
            enabled = await s_repo.get_bool(
                "ENABLE_FRONTIER_EXPLORER",
                self.scheduler.settings.ENABLE_FRONTIER_EXPLORER,
            )
            if not enabled:
                return {"skipped": True, "reason": "disabled"}

            f_repo = FrontierStateRepository(session)
            f_state = await f_repo.get_state()
            window_size = max(
                1,
                min(
                    200,
                    await s_repo.get_int(
                        "FRONTIER_WINDOW_SIZE",
                        f_state.frontier_window_size or self.scheduler.settings.FRONTIER_WINDOW_SIZE,
                    ),
                ),
            )
            base_pid = f_state.max_known_valid_pid

        full_window = list(range(base_pid + 1, base_pid + window_size + 1))
        eff_pool_len = max(0, min(max(head_count, head_pool_size), len(full_window)))
        head_pool = full_window[:eff_pool_len]
        tail_pool = full_window[eff_pool_len:]

        head_pids: list[int] = []
        if head_pool and head_count > 0:
            take_h = min(head_count, len(head_pool))
            if take_h >= len(head_pool):
                head_pids = list(head_pool)
            else:
                start_h = self._head_offset % len(head_pool)
                for i in range(take_h):
                    head_pids.append(head_pool[(start_h + i) % len(head_pool)])
                self._head_offset = (start_h + take_h) % len(head_pool)

        rolling_pids: list[int] = []
        if tail_pool and rolling_count > 0:
            take = min(rolling_count, len(tail_pool))
            start_idx = self._rolling_offset % len(tail_pool)
            for i in range(take):
                rolling_pids.append(tail_pool[(start_idx + i) % len(tail_pool)])
            self._rolling_offset = (start_idx + take) % len(tail_pool)

        target_pids = [*head_pids, *rolling_pids]
        if not target_pids:
            return {"scanned_count": 0, "discovered_pids": [], "results": []}

        return await self._execute_pid_range(
            target_pids,
            priority=PRIORITY_FRONTIER_FAST,
            respect_pause=True,
        )

    async def scan_range(self, start_pid: int, end_pid: int) -> dict[str, Any]:
        """Manual closed-interval frontier scan (`start_pid..end_pid`, max 50 PIDs)."""
        if start_pid <= 0 or end_pid < start_pid:
            raise ValueError("区间起止 PID 无效：要求 1 <= start_pid <= end_pid")
        span = end_pid - start_pid + 1
        if span > 50:
            raise ValueError(f"单次手动区间嗅探上限为 50 个 PID（当前请求 {span} 个）")

        pids = list(range(start_pid, end_pid + 1))
        return await self._execute_pid_range(
            pids,
            priority=PRIORITY_FRONTIER_POLL,
            respect_pause=True,
        )

    async def _execute_pid_range(
        self,
        pids: list[int],
        *,
        priority: int,
        respect_pause: bool,
    ) -> dict[str, Any]:
        discovered: list[int] = []
        probed_results: list[dict[str, Any]] = []

        async with self._scan_lock:
            self.scanning = True
            self.queued_pids = list(pids)
            try:
                for idx, pid in enumerate(pids):
                    if respect_pause and self.scheduler.paused:
                        break
                    if idx > 0:
                        await self.scheduler.sleep_inter_pid()
                        if respect_pause and self.scheduler.paused:
                            break

                    res = await self.scheduler.probe_single_pid(
                        pid,
                        priority=priority,
                        discovery_source="frontier",
                        evaluate_rules=True,
                        lane="fast_frontier",
                    )
                    self.queued_pids = [p for p in self.queued_pids if p != pid]
                    state_str = str(res.get("state") or "unknown")
                    probed_at = int(res.get("probed_at") or time.time())
                    scan_entry = {
                        "pid": pid,
                        "state": state_str,
                        "stock_status": state_str,
                        "probed_at": probed_at,
                    }
                    self.recent_scans.appendleft(scan_entry)
                    probed_results.append(scan_entry)

                    if state_str == "gated":
                        break
                    if state_str in ("in_stock", "out_of_stock"):
                        discovered.append(pid)
            finally:
                self.queued_pids = []
                self.scanning = False

        return {
            "scanned_count": len(probed_results),
            "discovered_pids": discovered,
            "results": probed_results,
        }


class AnnouncementExtractor:
    """Official `/announcementsrss.php`, `/announcements`, and `/pages/*` new PID extractor (`AC-05.2`)."""

    DEFAULT_PATHS: tuple[str, ...] = (
        "/announcementsrss.php",
        "/announcements",
    )

    def __init__(self, scheduler: TieredScheduler) -> None:
        self.scheduler = scheduler

    async def poll_announcements(
        self,
        extra_paths: Sequence[str] = (),
    ) -> dict[str, Any]:
        if self.scheduler.paused:
            return {"skipped": True, "reason": "paused", "extracted_pids": []}

        base = self.scheduler.settings.DMIT_BASE_URL.rstrip("/")
        paths = list(dict.fromkeys([*self.DEFAULT_PATHS, *extra_paths]))

        newly_extracted: list[int] = []
        probed_pids: list[int] = []

        for idx, path in enumerate(paths):
            if self.scheduler.paused:
                break
            if idx > 0:
                await self.scheduler.sleep_inter_pid()
                if self.scheduler.paused:
                    break

            target_url = path if path.startswith(("http://", "https://")) else f"{base}/{path.lstrip('/')}"
            snap = await self.scheduler.throttled_fetch_page(
                target_url,
                priority=PRIORITY_FRONTIER_POLL,
            )
            assert snap is not None

            gate_check = classify_pid_page(0, snap)
            if gate_check.state == "gated":
                await self.scheduler.session_guard.trip_gate(
                    status="challenge_gated",
                    gate_reason=gate_check.gate_reason,
                    cf_ray=gate_check.cf_ray or snap.cf_ray,
                    url=target_url,
                )
                break

            content_hash = hashlib.sha256((snap.html or "").encode("utf-8")).hexdigest()
            async with self.scheduler.db.session() as session:
                f_repo = FrontierStateRepository(session)
                if await f_repo.is_announcement_seen(target_url, content_hash):
                    continue
                pids = extract_pids_from_announcement(snap.html or "")
                await f_repo.mark_announcement_seen(target_url, content_hash)

                if pids:
                    p_repo_ann = ProductRepository(session)
                    fk_pid = (
                        pids[0]
                        if (await p_repo_ann.get_by_pid(pids[0])) is not None
                        else None
                    )
                    evt = await EventRepository(session).create_event(
                        kind="promo",
                        severity="info",
                        pid=fk_pid,
                        title=f"官网公告提取到 {len(pids)} 个关联套餐 PID",
                        message=f"来源 {path} 提取到 PID 列表：{', '.join(str(p) for p in pids)}，正立即触发直连核验。",
                        action_url=target_url,
                    )
                    evt_dict = evt.to_dict(include_deliveries=True)
                else:
                    evt_dict = None

            if evt_dict is not None:
                await self.scheduler.event_bus.publish(
                    "event.created",
                    {"event": evt_dict, **evt_dict},
                )

            for p in pids:
                if p not in newly_extracted:
                    newly_extracted.append(p)

        # Trigger immediate direct cart.php probe for every extracted PID (AC-05.2)
        for idx, pid in enumerate(newly_extracted):
            if self.scheduler.paused:
                break
            if idx > 0:
                await self.scheduler.sleep_inter_pid()
                if self.scheduler.paused:
                    break
            res = await self.scheduler.probe_single_pid(
                pid,
                priority=PRIORITY_SNIPE_POLL,
                discovery_source="announcement",
                evaluate_rules=True,
                lane="announcement",
            )
            probed_pids.append(pid)
            if res.get("state") == "gated":
                break

        return {
            "extracted_pids": newly_extracted,
            "probed_pids": probed_pids,
        }


class TieredScheduler:
    """4-tier jittered polling scheduler with direct `cart.php` probe loop and rule-trigger bridge."""

    def __init__(
        self,
        db: DatabaseManager,
        browser: BrowserDriverAdapter,
        event_bus: AsyncEventBus,
        session_guard: SessionGuard,
        settings: Settings,
        *,
        snipe_dispatcher: SnipeDispatcher | None = None,
        backoff_scale: float = 1.0,
        min_probe_gap_range_s: tuple[float, float] = DEFAULT_MIN_PROBE_GAP_RANGE_S,
        snipe_slice_max_pids: int = DEFAULT_SNIPE_SLICE_MAX_PIDS,
        special_low_slice_pids: int = DEFAULT_SPECIAL_LOW_SLICE_PIDS,
        regular_idle_slice_pids: int = DEFAULT_REGULAR_IDLE_SLICE_PIDS,
        heartbeat_interval_s: float = 5.0,
        rng: random.Random | None = None,
    ) -> None:
        self.db = db
        self.browser = browser
        self.event_bus = event_bus
        self.session_guard = session_guard
        self.settings = settings
        self.snipe_dispatcher = snipe_dispatcher
        self.backoff_scale = backoff_scale
        self.min_probe_gap_range_s = min_probe_gap_range_s
        self.snipe_slice_max_pids = max(1, snipe_slice_max_pids)
        self.special_low_slice_pids = max(1, special_low_slice_pids)
        self.regular_idle_slice_pids = max(1, regular_idle_slice_pids)
        self.heartbeat_interval_s = heartbeat_interval_s
        self.rng = rng or random.Random()

        self.session_guard.attach_scheduler(self)
        self.frontier_explorer = FrontierExplorer(self)
        self.announcement_extractor = AnnouncementExtractor(self)

        self._user_paused: bool = bool(settings.SCHEDULER_PAUSED)
        self._user_paused_explicit: bool = False
        self._gate_paused: bool = False
        self._running: bool = False
        self._tasks: list[asyncio.Task[None]] = []
        self._probe_lock = asyncio.Lock()
        self._throttle_lock = asyncio.Lock()
        self._snipe_wake = asyncio.Event()
        self._last_probe_finished_mono: float = 0.0
        self._last_catalog_sync_at: float = 0.0

        self.next_snipe_poll_at: int | None = None
        self.recorded_cycle_intervals: list[float] = []
        self.recorded_inter_pid_delays: list[float] = []
        self.recorded_throttle_delays: list[float] = []
        self.recent_probes: deque[dict[str, Any]] = deque(maxlen=200)
        self._probe_seq: int = 0

    def attach_checkout(self, checkout_orchestrator: Any) -> None:
        if hasattr(checkout_orchestrator, "enqueue_snipe"):
            self.snipe_dispatcher = checkout_orchestrator.enqueue_snipe

    @property
    def user_paused(self) -> bool:
        return self._user_paused

    @property
    def gate_paused(self) -> bool:
        return self._gate_paused or self.session_guard.is_circuit_open

    @property
    def paused(self) -> bool:
        return self._user_paused or self._gate_paused or self.session_guard.is_circuit_open

    def set_paused(self, paused: bool) -> None:
        self._user_paused = bool(paused)
        self._user_paused_explicit = True
        self._broadcast_pause_heartbeat_nowait()

    def pause(self) -> None:
        self.set_paused(True)

    def resume(self) -> None:
        self.set_paused(False)

    async def sync_pause_from_db(
        self,
        session: AsyncSession | None = None,
        *,
        force: bool = False,
    ) -> bool:
        """Load persisted `SCHEDULER_PAUSED` flag from `system_settings` into `_user_paused`."""
        if self._user_paused_explicit and not force:
            return self._user_paused

        async def _load(sess: AsyncSession) -> bool:
            secret_mgr = SecretManager.from_settings(self.settings)
            s_repo = SystemSettingsRepository(sess, secret_mgr)
            return await s_repo.get_bool("SCHEDULER_PAUSED", self.settings.SCHEDULER_PAUSED)

        if session is not None:
            loaded = await _load(session)
        else:
            async with self.db.session() as sess:
                loaded = await _load(sess)
        self._user_paused = bool(loaded)
        return self._user_paused

    async def set_user_paused(
        self,
        paused: bool,
        *,
        persist: bool = True,
        emit_event: bool = True,
        source: str = "web",
    ) -> dict[str, Any]:
        """Pause or resume global background polling, persist to SQLite, and broadcast live SSE state."""
        target = bool(paused)
        was_user_paused = self._user_paused
        self._user_paused = target
        self._user_paused_explicit = True

        evt_dict: dict[str, Any] | None = None
        snipe_s: int = self.settings.SNIPE_POLL_SECONDS
        now = int(time.time())

        async with self.db.session() as session:
            secret_mgr = SecretManager.from_settings(self.settings)
            s_repo = SystemSettingsRepository(session, secret_mgr)
            if persist:
                await s_repo.set_value(
                    "SCHEDULER_PAUSED",
                    "true" if target else "false",
                    group_name="scheduler",
                    is_encrypted=False,
                )
            snipe_s, _, _, _, _ = await self._get_poll_intervals(session)

            if emit_event and was_user_paused != target:
                source_note = "Telegram 指令" if source == "telegram" else "控制台操作"
                if target:
                    evt = await EventRepository(session).create_event(
                        kind="system",
                        severity="warning",
                        title="已手动暂停全局自动监控轮询",
                        message=(
                            f"通过{source_note}已暂停后台所有定时探测、前向新连号嗅探与目录巡航（不会向 DMIT 发送自动请求，已有盯盘与抢购规则完整保留）。"
                        ),
                        ts=now,
                    )
                else:
                    evt = await EventRepository(session).create_event(
                        kind="system",
                        severity="info",
                        title="已恢复全局自动监控轮询",
                        message=f"通过{source_note}已恢复后台分级探测与前向连号嗅探调度。",
                        ts=now,
                    )
                evt_dict = evt.to_dict(include_deliveries=True)

            status_dto = await self.get_scheduler_status(session)

        if not target:
            notify_fn = getattr(self.session_guard, "notify_scheduler_resumed", None)
            if callable(notify_fn):
                notify_fn()
            if self._running and not self.paused:
                # Only wake _snipe_loop immediately if a full poll interval already elapsed while paused,
                # preventing rapid Pause/Resume clicks from bursting requests to DMIT.
                if (
                    self._last_probe_finished_mono > 0.0
                    and (time.monotonic() - self._last_probe_finished_mono) >= float(snipe_s)
                ):
                    self._snipe_wake.set()
                elif self.next_snipe_poll_at is None or self.next_snipe_poll_at <= now:
                    self.next_snipe_poll_at = int(
                        now + compute_jittered_interval(float(snipe_s), rng=self.rng)
                    )
                    status_dto["next_snipe_poll_at"] = self.next_snipe_poll_at

        await self.event_bus.publish(
            "heartbeat",
            {
                "paused": self.paused,
                "user_paused": self._user_paused,
                "gate_paused": self.gate_paused,
                "next_snipe_poll_at": self.next_snipe_poll_at,
                "snipe_poll_seconds": snipe_s,
                "ts": now,
            },
        )
        if evt_dict is not None:
            await self.event_bus.publish(
                "event.created",
                {"event": evt_dict, **evt_dict},
            )

        return status_dto

    def _broadcast_pause_heartbeat_nowait(self) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                self.event_bus.publish(
                    "heartbeat",
                    {
                        "paused": self.paused,
                        "user_paused": self._user_paused,
                        "gate_paused": self.gate_paused,
                        "next_snipe_poll_at": self.next_snipe_poll_at,
                        "ts": int(time.time()),
                    },
                )
            )
        except RuntimeError:
            pass

    def pause_for_gate(self, _reason: str = "") -> None:
        self._gate_paused = True
        self._broadcast_pause_heartbeat_nowait()

    def resume_from_gate(self) -> None:
        self._gate_paused = False
        self._broadcast_pause_heartbeat_nowait()

    async def throttled_fetch_page(
        self,
        url: str,
        *,
        priority: int,
        abort_if_newly_gated: bool = False,
        was_open_at_entry: bool = False,
    ) -> RawPageSnapshot | None:
        """Serialize probe/catalog page fetches and enforce jittered minimum gap so bursts don't trip Cloudflare.

        Note: `CheckoutOrchestrator` uses `browser.run_exclusive_checkout` (`priority=0`) directly and
        completely bypasses this probe throttle for zero-latency sniping.
        """
        async with self._throttle_lock:
            if (
                abort_if_newly_gated
                and not was_open_at_entry
                and self.session_guard.is_circuit_open
            ):
                return None

            if self.backoff_scale > 0.0 and self._last_probe_finished_mono > 0.0:
                low_s, high_s = self.min_probe_gap_range_s
                target_gap = self.rng.uniform(low_s, high_s) * self.backoff_scale
                elapsed = time.monotonic() - self._last_probe_finished_mono
                wait_s = target_gap - elapsed
                if wait_s > 0.0:
                    self.recorded_throttle_delays.append(wait_s)
                    await asyncio.sleep(wait_s)
                    if (
                        abort_if_newly_gated
                        and not was_open_at_entry
                        and self.session_guard.is_circuit_open
                    ):
                        return None

            try:
                return await self.browser.fetch_page(url, priority=priority)
            finally:
                self._last_probe_finished_mono = time.monotonic()

    async def reload_settings(self) -> None:
        """Refresh runtime poll cadence & pause state after PATCH /api/v1/settings and broadcast immediate heartbeat."""
        was_user_paused = self._user_paused
        async with self.db.session() as session:
            await self.sync_pause_from_db(session, force=True)
            snipe_s, _, _, _, _ = await self._get_poll_intervals(session)
        if was_user_paused and not self._user_paused:
            notify_fn = getattr(self.session_guard, "notify_scheduler_resumed", None)
            if callable(notify_fn):
                notify_fn()
        if self._running:
            self.next_snipe_poll_at = int(
                time.time() + compute_jittered_interval(float(snipe_s), rng=self.rng)
            )
        await self.event_bus.publish(
            "heartbeat",
            {
                "paused": self.paused,
                "user_paused": self._user_paused,
                "gate_paused": self.gate_paused,
                "next_snipe_poll_at": self.next_snipe_poll_at,
                "snipe_poll_seconds": snipe_s,
                "ts": int(time.time()),
            },
        )

    async def sleep_inter_pid(self) -> float:
        delay = compute_inter_pid_delay(
            backoff_scale=self.backoff_scale,
            rng=self.rng,
        )
        self.recorded_inter_pid_delays.append(delay)
        if delay > 0:
            await asyncio.sleep(delay)
        return delay

    async def _get_poll_intervals(self, session: AsyncSession) -> tuple[int, int, int, int, int]:
        secret_mgr = SecretManager.from_settings(self.settings)
        s_repo = SystemSettingsRepository(session, secret_mgr)
        snipe_s = max(
            15,
            await s_repo.get_int("SNIPE_POLL_SECONDS", self.settings.SNIPE_POLL_SECONDS),
        )
        watch_fallback = await s_repo.get_int(
            "WATCHLIST_POLL_SECONDS",
            self.settings.SPECIAL_LOW_POLL_SECONDS,
        )
        special_low_s = max(
            15,
            await s_repo.get_int("SPECIAL_LOW_POLL_SECONDS", watch_fallback),
        )
        ann_s = max(
            30,
            await s_repo.get_int(
                "ANNOUNCEMENT_POLL_SECONDS",
                self.settings.ANNOUNCEMENT_POLL_SECONDS,
            ),
        )
        cat_s = max(
            60,
            await s_repo.get_int("CATALOG_POLL_SECONDS", self.settings.CATALOG_POLL_SECONDS),
        )
        regular_s = max(
            60,
            await s_repo.get_int("REGULAR_POLL_SECONDS", cat_s),
        )
        return snipe_s, special_low_s, ann_s, cat_s, regular_s

    async def resolve_polling_plan(self, session: AsyncSession | None = None) -> PollingPlan:
        """Compute 4-tier anti-dilution polling plan ordered by priority & staleness (`last_probed_at ASC`).

        Hierarchy:
        - Fast Lane (`snipe_pids`): Explicit `PidWatchRule` (`watch_only` 补货提醒 / `dry_run` / `auto_buy`) FIRST,
          followed by pre-created frontier PIDs (`probe_tier == 'snipe'`) and armed `ValueSnipeRule` candidates.
        - Special Low-Freq Cruise (`watchlist_pids`): Known `is_special=True` plans (e.g. `MALIBU`) without explicit `PidWatchRule`.
        - Regular Idle Cruise (`regular_pids`): Standard daily-restock `is_special=False` plans without explicit `PidWatchRule`.
        """

        async def _compute(sess: AsyncSession) -> PollingPlan:
            products = await ProductRepository(sess).list_products()
            armed_pid_rules = await PidWatchRuleRepository(sess).list_rules(status="armed")
            armed_value_rules = await ValueSnipeRuleRepository(sess).list_rules(status="armed")
            active_value_rules = [
                vr for vr in armed_value_rules if vr.matched_orders_count < vr.max_orders
            ]

            pid_rule_by_pid: dict[int, PidWatchRuleModel] = {r.pid: r for r in armed_pid_rules}
            snipe_entries: list[tuple[int, int, int]] = []
            watchlist_entries: list[tuple[int, int]] = []
            regular_entries: list[tuple[int, int]] = []
            in_stock_special = 0

            seen_pids: set[int] = set()
            for prod in products:
                seen_pids.add(prod.pid)
                if prod.is_special and prod.stock_status == "in_stock":
                    in_stock_special += 1

                has_armed_pid_rule = prod.pid in pid_rule_by_pid
                matches_value_candidate = False
                if active_value_rules and (
                    prod.is_special
                    or any(vr.scope == "all_catalog" for vr in active_value_rules)
                ):
                    matches_value_candidate = any(
                        product_is_candidate_for_value_rule(vr, prod)
                        for vr in active_value_rules
                    )

                last_probed = int(prod.last_probed_at or 0)
                if (
                    has_armed_pid_rule
                    or matches_value_candidate
                    or prod.probe_tier == "snipe"
                ):
                    prio_rank = 0 if has_armed_pid_rule else 1
                    snipe_entries.append((prio_rank, last_probed, prod.pid))
                elif prod.is_special and prod.stock_status != "not_found":
                    watchlist_entries.append((last_probed, prod.pid))
                elif not prod.is_special and prod.stock_status != "not_found":
                    regular_entries.append((last_probed, prod.pid))

            # Include any PID referenced by an armed PidWatchRule even if product wasn't listed yet (AC-04.2)
            existing_snipe_set = {pid for _, _, pid in snipe_entries}
            for rule_pid in pid_rule_by_pid:
                if rule_pid not in seen_pids and rule_pid not in existing_snipe_set:
                    snipe_entries.append((0, 0, rule_pid))

            snipe_entries.sort()
            watchlist_entries.sort()
            regular_entries.sort()

            return PollingPlan(
                snipe_pids=[pid for _, _, pid in snipe_entries],
                watchlist_pids=[pid for _, pid in watchlist_entries],
                regular_pids=[pid for _, pid in regular_entries],
                in_stock_special_count=in_stock_special,
            )

        if session is not None:
            return await _compute(session)
        async with self.db.session() as sess:
            return await _compute(sess)

    async def get_scheduler_status(self, session: AsyncSession | None = None) -> dict[str, Any]:
        async def _build(sess: AsyncSession) -> dict[str, Any]:
            plan = await self.resolve_polling_plan(sess)
            snipe_s, special_low_s, _, _, regular_s = await self._get_poll_intervals(sess)
            return {
                "paused": self.paused,
                "user_paused": self._user_paused,
                "gate_paused": self.gate_paused,
                "next_snipe_poll_at": self.next_snipe_poll_at,
                "snipe_poll_seconds": snipe_s,
                "special_low_poll_seconds": special_low_s,
                "regular_poll_seconds": regular_s,
                "active_snipe_pids_count": len(plan.snipe_pids),
                "active_watchlist_pids_count": len(plan.watchlist_pids),
                "active_regular_pids_count": len(plan.regular_pids),
                "in_stock_special_count": plan.in_stock_special_count,
            }

        if session is not None:
            return await _build(session)
        async with self.db.session() as sess:
            return await _build(sess)

    async def start(self) -> None:
        if self._running:
            return
        await self.sync_pause_from_db()
        await self.session_guard.sync_from_db()
        if self.session_guard.is_circuit_open:
            self._gate_paused = True

        self._running = True
        self._tasks = [
            asyncio.create_task(self._snipe_loop(), name="dmit-tier-snipe"),
            asyncio.create_task(self._watchlist_loop(), name="dmit-tier-watchlist"),
            asyncio.create_task(self._discovery_loop(), name="dmit-tier-discovery"),
            asyncio.create_task(self._catalog_loop(), name="dmit-tier-catalog"),
            asyncio.create_task(self._heartbeat_loop(), name="dmit-sse-heartbeat"),
        ]

    async def stop(self) -> None:
        self._running = False
        self._snipe_wake.set()
        tasks = list(self._tasks)
        self._tasks.clear()
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _heartbeat_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self.heartbeat_interval_s)
                await self.event_bus.publish(
                    "heartbeat",
                    {
                        "paused": self.paused,
                        "user_paused": self._user_paused,
                        "gate_paused": self.gate_paused,
                        "next_snipe_poll_at": self.next_snipe_poll_at,
                        "ts": int(time.time()),
                    },
                )
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("Heartbeat loop error", exc_info=True)

    async def _snipe_loop(self) -> None:
        while self._running:
            try:
                async with self.db.session() as session:
                    snipe_s, _, _, _, _ = await self._get_poll_intervals(session)
                wait_s = compute_jittered_interval(
                    float(snipe_s),
                    jitter_ratio=0.25,
                    rng=self.rng,
                )
                self.recorded_cycle_intervals.append(wait_s)
                self.next_snipe_poll_at = int(time.time() + wait_s)
                self._snipe_wake.clear()
                try:
                    await asyncio.wait_for(self._snipe_wake.wait(), timeout=wait_s)
                except TimeoutError:
                    pass
                if not self._running:
                    break
                if not self.paused:
                    # 1. Fast-lane bounded slice (default <= 2 PIDs) for explicit PidWatchRule / high-priority snipe PIDs
                    await self.run_snipe_cycle(max_pids=self.snipe_slice_max_pids)
                if self._running and not self.paused:
                    # 2. Fast-lane special care for unallocated future PIDs (1 Hot Head + 1 Rolling Window Slice)
                    await self.frontier_explorer.explore_fast_slice()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Unhandled error in snipe tier loop")
                await asyncio.sleep(2.0)

    async def _watchlist_loop(self) -> None:
        while self._running:
            try:
                async with self.db.session() as session:
                    _, special_low_s, _, _, _ = await self._get_poll_intervals(session)
                # Wake gently every ~35-45s and probe at most 1~2 due known special PIDs (e.g. MALIBU every 900s)
                tick_base = min(40.0, float(special_low_s))
                wait_s = compute_jittered_interval(tick_base, rng=self.rng)
                await asyncio.sleep(wait_s)
                if not self._running:
                    break
                if not self.paused:
                    await self.run_special_low_slice(max_pids=self.special_low_slice_pids)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Unhandled error in watchlist tier loop")
                await asyncio.sleep(5.0)

    async def _discovery_loop(self) -> None:
        while self._running:
            try:
                async with self.db.session() as session:
                    _, _, ann_s, _, _ = await self._get_poll_intervals(session)
                wait_s = compute_jittered_interval(float(ann_s), rng=self.rng)
                await asyncio.sleep(wait_s)
                if not self._running:
                    break
                if not self.paused:
                    # Unallocated frontier PIDs are already cared for in _snipe_loop; poll announcements here
                    await self.announcement_extractor.poll_announcements()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Unhandled error in discovery tier loop")
                await asyncio.sleep(5.0)

    async def _catalog_loop(self) -> None:
        while self._running:
            try:
                async with self.db.session() as session:
                    _, _, _, cat_s, _ = await self._get_poll_intervals(session)
                tick_base = min(60.0, float(cat_s))
                wait_s = compute_jittered_interval(tick_base, rng=self.rng)
                await asyncio.sleep(wait_s)
                if not self._running:
                    break
                if not self.paused:
                    await self.run_regular_idle_slice(max_pids=self.regular_idle_slice_pids)
                if (
                    self._running
                    and not self.paused
                    and (time.time() - self._last_catalog_sync_at) >= float(cat_s)
                ):
                    await self.run_catalog_cycle()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Unhandled error in catalog tier loop")
                await asyncio.sleep(10.0)

    async def run_snipe_cycle(self, *, max_pids: int | None = None) -> list[dict[str, Any]]:
        """Execute one sequential jittered direct-probe cycle over `snipe`-tier PIDs."""
        if self.paused:
            return []
        plan = await self.resolve_polling_plan()
        target_pids = (
            plan.snipe_pids
            if max_pids is None
            else plan.snipe_pids[: max(1, max_pids)]
        )
        return await self._probe_batch(
            target_pids,
            priority=PRIORITY_SNIPE_POLL,
            lane="fast_rule",
        )

    async def run_watchlist_cycle(self, *, max_pids: int | None = None) -> list[dict[str, Any]]:
        """Execute one sequential jittered direct-probe cycle over `watchlist`-tier special PIDs."""
        if self.paused:
            return []
        plan = await self.resolve_polling_plan()
        target_pids = plan.watchlist_pids if max_pids is None else plan.watchlist_pids[: max(1, max_pids)]
        return await self._probe_batch(
            target_pids,
            priority=PRIORITY_WATCHLIST_POLL,
            lane="special_low",
        )

    async def run_special_low_slice(
        self,
        *,
        max_pids: int = DEFAULT_SPECIAL_LOW_SLICE_PIDS,
        now_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        """Low-frequency slice for known special PIDs without `PidWatchRule` (e.g. MALIBU every 900s, <=2/tick)."""
        if self.paused:
            return []
        now = int(time.time()) if now_ts is None else int(now_ts)
        due_pids: list[int] = []
        async with self.db.session() as session:
            _, special_low_s, _, _, _ = await self._get_poll_intervals(session)
            plan = await self.resolve_polling_plan(session)
            p_repo = ProductRepository(session)
            for pid in plan.watchlist_pids:
                prod = await p_repo.get_by_pid(pid)
                last_ts = int(prod.last_probed_at or 0) if prod is not None else 0
                if (now - last_ts) >= special_low_s:
                    due_pids.append(pid)
                    if len(due_pids) >= max(1, max_pids):
                        break

        results: list[dict[str, Any]] = []
        for idx, pid in enumerate(due_pids):
            if self.paused:
                break
            if idx > 0:
                await self.sleep_inter_pid()
                if self.paused:
                    break
            res = await self.probe_single_pid(
                pid,
                priority=PRIORITY_WATCHLIST_POLL,
                discovery_source="poll",
                evaluate_rules=True,
                lane="special_low",
            )
            results.append(res)
            if res.get("state") == "gated":
                break
        return results

    async def run_regular_idle_slice(
        self,
        *,
        max_pids: int = DEFAULT_REGULAR_IDLE_SLICE_PIDS,
        now_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        """Lowest-frequency idle slice for regular daily-restock plans (`is_special=False`, every 3600s, <=1/tick)."""
        if self.paused:
            return []
        now = int(time.time()) if now_ts is None else int(now_ts)
        due_pids: list[int] = []
        async with self.db.session() as session:
            _, _, _, _, regular_s = await self._get_poll_intervals(session)
            plan = await self.resolve_polling_plan(session)
            p_repo = ProductRepository(session)
            for pid in plan.regular_pids:
                prod = await p_repo.get_by_pid(pid)
                last_ts = int(prod.last_probed_at or 0) if prod is not None else 0
                if (now - last_ts) >= regular_s:
                    due_pids.append(pid)
                    if len(due_pids) >= max(1, max_pids):
                        break

        results: list[dict[str, Any]] = []
        for pid in due_pids:
            if self.paused:
                break
            res = await self.probe_single_pid(
                pid,
                priority=PRIORITY_CATALOG_POLL,
                discovery_source="poll",
                evaluate_rules=True,
                lane="regular_low",
            )
            results.append(res)
            if res.get("state") == "gated":
                break
        return results

    async def run_frontier_and_announcements_cycle(self) -> dict[str, Any]:
        """Run announcement PID extraction followed by forward sequential PID window exploration."""
        if self.paused:
            return {"skipped": True, "reason": "paused"}
        ann_res = await self.announcement_extractor.poll_announcements()
        if self.paused:
            return {"announcements": ann_res, "frontier": {"skipped": True, "reason": "paused"}}
        front_res = await self.frontier_explorer.explore_window()
        return {"announcements": ann_res, "frontier": front_res}

    async def run_catalog_cycle(self) -> dict[str, Any]:
        """Low-frequency `/pages/pricing` background sync that NEVER overwrites `is_special` direct state (AC-03.3)."""
        if self.paused:
            return {"skipped": True, "reason": "paused"}
        base = self.settings.DMIT_BASE_URL.rstrip("/")
        url = f"{base}/pages/pricing"
        snap = await self.throttled_fetch_page(url, priority=PRIORITY_CATALOG_POLL)
        assert snap is not None

        gate_check = classify_pid_page(0, snap)
        if gate_check.state == "gated":
            await self.session_guard.trip_gate(
                status="challenge_gated",
                gate_reason=gate_check.gate_reason,
                cf_ray=gate_check.cf_ray or snap.cf_ray,
                url=url,
            )
            return {"gated": True}

        self._last_catalog_sync_at = time.time()
        pids = extract_pids_from_announcement(snap.html or "")
        soup = BeautifulSoup(snap.html or "", "lxml")
        synced = 0

        async with self.db.session() as session:
            p_repo = ProductRepository(session)
            r_repo = PidWatchRuleRepository(session)
            for pid in pids:
                existing = await p_repo.get_by_pid(pid)
                has_rule = (await r_repo.get_by_pid(pid)) is not None
                # AC-03.3: NEVER overwrite special PIDs or rule-bound PIDs from /pages/pricing!
                if (existing is not None and existing.is_special) or has_rule:
                    continue

                link_el = soup.select_one(f'a[href*="pid={pid}"]')
                card_name = None
                if link_el is not None:
                    card = link_el.find_parent(["div", "article", "li", "tr"])
                    if card is not None:
                        h_el = card.find(["h1", "h2", "h3", "h4", "strong"])
                        if h_el is not None:
                            card_name = " ".join(h_el.get_text(" ", strip=True).split())

                await p_repo.upsert_product(
                    pid,
                    name=card_name or (existing.name if existing else f"DMIT Catalog PID {pid}"),
                    is_special=False,
                    probe_tier="catalog",
                    discovery_source="catalog",
                )
                synced += 1

        return {"catalog_pids_found": len(pids), "synced_non_special": synced}

    def _append_probe_log(
        self,
        *,
        pid: int,
        lane: str,
        state_str: str,
        elapsed_ms: int,
        probed_at: int,
        discovery_source: str = "manual",
        product_dict: dict[str, Any] | None = None,
        fallback_name: str | None = None,
    ) -> dict[str, Any]:
        self._probe_seq += 1
        seq = self._probe_seq
        lane_key = lane or "manual"
        lane_label = resolve_lane_label(lane_key)

        if isinstance(product_dict, dict):
            resolved_name = str(
                product_dict.get("name") or fallback_name or f"DMIT PID {pid}"
            )
            region_code = str(product_dict.get("region_code") or "OTHER")
            line_tier = str(product_dict.get("line_tier") or "other")
            min_annual_usd = product_dict.get("min_annual_usd")
            value_score = product_dict.get("value_score")
            value_grade = product_dict.get("value_grade")
        else:
            if state_str == "not_found" and (
                lane_key == "fast_frontier" or discovery_source == "frontier"
            ):
                resolved_name = f"未分配前哨连号 #{pid}"
            elif state_str == "not_found":
                resolved_name = f"未分配空号 #{pid}"
            else:
                resolved_name = str(fallback_name or f"DMIT PID {pid}")
            region_code = "OTHER"
            line_tier = "other"
            min_annual_usd = None
            value_score = None
            value_grade = None

        entry: dict[str, Any] = {
            "seq": seq,
            "pid": pid,
            "name": resolved_name,
            "lane": lane_key,
            "lane_label": lane_label,
            "stock_status": state_str,
            "elapsed_ms": int(elapsed_ms or 0),
            "probed_at": int(probed_at),
            "region_code": region_code,
            "line_tier": line_tier,
            "min_annual_usd": min_annual_usd,
            "value_score": value_score,
            "value_grade": value_grade,
        }
        self.recent_probes.appendleft(entry)
        return entry

    async def get_recent_probes(
        self,
        *,
        limit: int = 100,
        session: AsyncSession | None = None,
    ) -> list[dict[str, Any]]:
        """Return newest-first probe telemetry ring buffer, hydrating from DB if empty after startup."""
        eff_limit = max(1, min(200, int(limit)))
        if self.recent_probes:
            return list(self.recent_probes)[:eff_limit]

        async def _hydrate(sess: AsyncSession) -> list[dict[str, Any]]:
            products = await ProductRepository(sess).list_products()
            f_state = await FrontierStateRepository(sess).get_state()
            empty_map = json.loads(f_state.probed_empty_pids_json or "{}")

            candidates: list[dict[str, Any]] = []
            seen_pids: set[int] = set()
            for prod in products:
                seen_pids.add(prod.pid)
                if prod.last_probed_at is None or int(prod.last_probed_at) <= 0:
                    continue
                if (
                    prod.pid_rule is not None and prod.pid_rule.status == "armed"
                ) or prod.probe_tier == "snipe":
                    lane_key = "fast_rule"
                elif prod.is_special:
                    lane_key = "special_low"
                else:
                    lane_key = "regular_low"

                candidates.append(
                    {
                        "pid": prod.pid,
                        "name": prod.name,
                        "lane": lane_key,
                        "lane_label": resolve_lane_label(lane_key),
                        "stock_status": prod.stock_status,
                        "elapsed_ms": int(prod.last_probe_ms or 0),
                        "probed_at": int(prod.last_probed_at),
                        "region_code": prod.region_code,
                        "line_tier": prod.line_tier,
                        "min_annual_usd": prod.min_annual_usd,
                        "value_score": prod.value_score,
                        "value_grade": prod.value_grade,
                    }
                )

            if isinstance(empty_map, dict):
                for raw_pid, raw_ts in empty_map.items():
                    try:
                        ep_pid = int(raw_pid)
                        ep_ts = int(raw_ts or 0)
                    except (TypeError, ValueError):
                        continue
                    if ep_pid <= 0 or ep_ts <= 0 or ep_pid in seen_pids:
                        continue
                    candidates.append(
                        {
                            "pid": ep_pid,
                            "name": f"未分配前哨连号 #{ep_pid}",
                            "lane": "fast_frontier",
                            "lane_label": resolve_lane_label("fast_frontier"),
                            "stock_status": "not_found",
                            "elapsed_ms": 0,
                            "probed_at": ep_ts,
                            "region_code": "OTHER",
                            "line_tier": "other",
                            "min_annual_usd": None,
                            "value_score": None,
                            "value_grade": None,
                        }
                    )

            if not candidates:
                return []

            candidates.sort(key=lambda item: (int(item["probed_at"]), int(item["pid"])))
            trimmed_oldest_first = candidates[-200:]
            if not self.recent_probes:
                for entry in trimmed_oldest_first:
                    self._probe_seq += 1
                    self.recent_probes.appendleft(
                        {
                            "seq": self._probe_seq,
                            **entry,
                        }
                    )
            return list(self.recent_probes)[:eff_limit]

        if session is not None:
            return await _hydrate(session)
        async with self.db.session() as sess:
            return await _hydrate(sess)

    async def _probe_batch(
        self,
        pids: Sequence[int],
        *,
        priority: int,
        lane: str = "fast_rule",
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        # Serialize automated batch execution so adjacent PID probes never collide concurrently (AC-06.1)
        async with self._probe_lock:
            for idx, pid in enumerate(pids):
                if self.paused:
                    break
                if idx > 0:
                    await self.sleep_inter_pid()
                    if self.paused:
                        break
                res = await self.probe_single_pid(
                    pid,
                    priority=priority,
                    discovery_source="poll",
                    evaluate_rules=True,
                    lane=lane,
                )
                results.append(res)
                if res.get("state") == "gated":
                    break
        return results

    async def probe_single_pid(
        self,
        pid: int,
        *,
        priority: int = PRIORITY_MANUAL_PROBE,
        discovery_source: str = "manual",
        evaluate_rules: bool = True,
        is_special: bool | None = None,
        lane: str = "manual",
    ) -> dict[str, Any]:
        """Direct probe `{DMIT_BASE_URL}/cart.php?a=add&pid={pid}&language=english` via `nodriver`."""
        base = self.settings.DMIT_BASE_URL.rstrip("/")
        target_url = f"{base}/cart.php?a=add&pid={pid}&language=english"
        was_open_at_entry = self.session_guard.is_circuit_open
        snap = await self.throttled_fetch_page(
            target_url,
            priority=priority,
            abort_if_newly_gated=True,
            was_open_at_entry=was_open_at_entry,
        )
        if snap is None:
            now = int(time.time())
            existing_dict: dict[str, Any] | None = None
            async with self.db.session() as session:
                existing_row = await ProductRepository(session).get_by_pid(pid)
                if existing_row is not None:
                    existing_dict = existing_row.to_dict()
            base_aborted = (
                dict(existing_dict)
                if isinstance(existing_dict, dict)
                else {
                    "pid": pid,
                    "name": f"DMIT PID {pid}",
                    "stock_status": "gated",
                }
            )
            return {
                **base_aborted,
                "pid": pid,
                "state": "gated",
                "stock_status": "gated",
                "probed_at": now,
                "elapsed_ms": 0,
                "aborted_by_circuit_breaker": True,
                "probed": {
                    "pid": pid,
                    "state": "gated",
                    "gate_reason": "aborted_burst_after_gate_trip",
                },
                "product": existing_dict,
            }

        probed = classify_pid_page(pid, snap)
        now = int(time.time())

        if probed.state == "gated":
            product_dict: dict[str, Any] | None = None
            async with self.db.session() as session:
                p_repo = ProductRepository(session)
                existing = await p_repo.get_by_pid(pid)
                if existing is not None:
                    updated = await p_repo.upsert_product(
                        pid,
                        stock_status="gated",
                        last_probed_at=now,
                        last_probe_ms=snap.elapsed_ms,
                    )
                    product_dict = updated.to_dict()

            await self.session_guard.trip_gate(
                status="challenge_gated",
                gate_reason=probed.gate_reason,
                cf_ray=probed.cf_ray or snap.cf_ray,
                pid=pid,
                url=target_url,
            )
            gated_log_entry = self._append_probe_log(
                pid=pid,
                lane=lane,
                state_str="gated",
                elapsed_ms=snap.elapsed_ms,
                probed_at=now,
                discovery_source=discovery_source,
                product_dict=product_dict,
                fallback_name=probed.name,
            )
            await self.event_bus.publish(
                "probe.completed",
                {
                    **gated_log_entry,
                    "gate_reason": probed.gate_reason,
                    "cf_ray": probed.cf_ray or snap.cf_ray,
                    **({"product": product_dict} if product_dict else {}),
                },
            )
            base_gated_fields = (
                dict(product_dict)
                if isinstance(product_dict, dict)
                else {
                    "pid": pid,
                    "name": gated_log_entry["name"],
                    "stock_status": "gated",
                }
            )
            return {
                **base_gated_fields,
                "seq": gated_log_entry["seq"],
                "lane": gated_log_entry["lane"],
                "lane_label": gated_log_entry["lane_label"],
                "pid": pid,
                "state": "gated",
                "stock_status": "gated",
                "probed_at": now,
                "elapsed_ms": snap.elapsed_ms,
                "probed": probed.to_dict(),
                "product": product_dict,
            }

        prev_status: str | None = None
        was_newly_discovered = False
        product_dict = None
        created_events: list[dict[str, Any]] = []
        snipe_jobs: list[dict[str, Any]] = []

        async with self.db.session() as session:
            p_repo = ProductRepository(session)
            f_repo = FrontierStateRepository(session)
            existing = await p_repo.get_by_pid(pid)
            prev_status = existing.stock_status if existing is not None else None
            was_newly_discovered = existing is None

            if probed.state == "in_stock":
                effective_name = probed.name or (
                    existing.name if existing else f"DMIT PID {pid}"
                )
                effective_specs = probed.raw_specs or (
                    existing.raw_specs if existing else ""
                )
                initial_val = score_product(
                    name=effective_name,
                    raw_specs=effective_specs,
                    cycles=probed.cycles,
                )
                merged_hw = HardwareSpecs(
                    cpu_cores=initial_val.hardware.cpu_cores
                    or (float(existing.cpu_cores or 0.0) if existing else 0.0),
                    ram_gb=initial_val.hardware.ram_gb
                    or (float(existing.ram_gb or 0.0) if existing else 0.0),
                    disk_gb=initial_val.hardware.disk_gb
                    or (float(existing.disk_gb or 0.0) if existing else 0.0),
                    traffic_gb=initial_val.hardware.traffic_gb
                    or (float(existing.traffic_gb or 0.0) if existing else 0.0),
                    port_gbps=initial_val.hardware.port_gbps
                    or (float(existing.port_gbps or 0.0) if existing else 0.0),
                )
                val = score_product(
                    name=effective_name,
                    raw_specs=effective_specs,
                    cycles=probed.cycles,
                    region_code=(
                        initial_val.region_code
                        if initial_val.region_code != "OTHER"
                        else (existing.region_code if existing else None)
                    ),
                    line_tier=(
                        initial_val.line_tier
                        if initial_val.line_tier != "other"
                        else (existing.line_tier if existing else None)
                    ),
                    hardware=merged_hw,
                )
                cycles_payload = {k: v.to_dict() for k, v in probed.cycles.items()}
                options_payload = {
                    k: [[ov, ol] for ov, ol in opts]
                    for k, opts in probed.config_options.items()
                }
                resolved_source = (
                    existing.discovery_source
                    if existing is not None
                    else (discovery_source if discovery_source != "poll" else "manual")
                )
                resolved_tier = (
                    "snipe"
                    if discovery_source in ("frontier", "announcement")
                    else (existing.probe_tier if existing is not None else "watchlist")
                )
                prod_model = await p_repo.upsert_product(
                    pid,
                    name=probed.name or (existing.name if existing else f"DMIT PID {pid}"),
                    is_special=(
                        is_special
                        if is_special is not None
                        else (existing.is_special if existing is not None else True)
                    ),
                    probe_tier=resolved_tier,
                    stock_status="in_stock",
                    region_code=val.region_code,
                    line_tier=val.line_tier,
                    cpu_cores=val.hardware.cpu_cores,
                    ram_gb=val.hardware.ram_gb,
                    disk_gb=val.hardware.disk_gb,
                    traffic_gb=val.hardware.traffic_gb,
                    port_gbps=val.hardware.port_gbps,
                    raw_specs=probed.raw_specs or (existing.raw_specs if existing else ""),
                    cycles=cycles_payload,
                    options=options_payload,
                    min_annual_usd=(
                        float(val.min_annual_usd) if val.min_annual_usd is not None else None
                    ),
                    best_cycle=val.best_cycle,
                    value_score=val.value_score,
                    value_grade=val.value_grade,
                    discovery_source=resolved_source,
                    last_probed_at=now,
                    last_probe_ms=snap.elapsed_ms,
                    last_in_stock_at=now,
                )
                await f_repo.record_valid_pid(pid)
                product_dict = prod_model.to_dict()

                if was_newly_discovered and discovery_source in ("frontier", "announcement"):
                    disc_evt = await EventRepository(session).create_event(
                        kind="new_pid",
                        severity="success",
                        pid=pid,
                        title=f"发现全新现货特殊套餐：{prod_model.name} (PID #{pid})",
                        message=(
                            f"通过 {discovery_source} 发现新上架现货 {prod_model.name}，"
                            f"最低折算年付 USD {prod_model.min_annual_usd}，评分 {prod_model.value_score} ({prod_model.value_grade})。"
                        ),
                        action_url=target_url,
                        ts=now,
                    )
                    created_events.append(disc_evt.to_dict(include_deliveries=True))

                if evaluate_rules:
                    evts, jobs = await self._evaluate_rules_in_session(
                        session,
                        prod_model=prod_model,
                        prev_status=prev_status,
                        was_newly_discovered=was_newly_discovered,
                        target_url=target_url,
                        now=now,
                    )
                    created_events.extend(evts)
                    snipe_jobs.extend(jobs)

            elif probed.state == "out_of_stock":
                if existing is not None or discovery_source in ("manual", "frontier", "announcement"):
                    resolved_tier = (
                        "snipe"
                        if (existing is None and discovery_source in ("frontier", "announcement"))
                        else (existing.probe_tier if existing is not None else "watchlist")
                    )
                    resolved_source = (
                        existing.discovery_source
                        if existing is not None
                        else (discovery_source if discovery_source != "poll" else "manual")
                    )
                    prod_model = await p_repo.upsert_product(
                        pid,
                        is_special=(
                            is_special
                            if is_special is not None
                            else (existing.is_special if existing is not None else True)
                        ),
                        probe_tier=resolved_tier,
                        stock_status="out_of_stock",
                        discovery_source=resolved_source,
                        last_probed_at=now,
                        last_probe_ms=snap.elapsed_ms,
                    )
                    await f_repo.record_valid_pid(pid)
                    product_dict = prod_model.to_dict()

                    # AC-05.1: Newly discovered pre-created out_of_stock PID automatically promoted to snipe pool!
                    if was_newly_discovered and discovery_source == "frontier":
                        pre_evt = await EventRepository(session).create_event(
                            kind="new_pid",
                            severity="info",
                            pid=pid,
                            title=f"前向嗅探发现预上架隐藏款 PID #{pid}（当前缺货待放货）",
                            message=(
                                f"增量连号嗅探器检测到未公开预创建商品 PID #{pid}（Out of Stock），"
                                "已自动建档并提权至高频抢购盯盘池！"
                            ),
                            action_url=target_url,
                            ts=now,
                        )
                        created_events.append(pre_evt.to_dict(include_deliveries=True))

            else:  # not_found
                if existing is not None:
                    prod_model = await p_repo.upsert_product(
                        pid,
                        stock_status="not_found",
                        last_probed_at=now,
                        last_probe_ms=snap.elapsed_ms,
                    )
                    product_dict = prod_model.to_dict()
                elif discovery_source == "frontier":
                    await f_repo.record_empty_pid_probe(pid, probed_at=now)

        # Record telemetry ring buffer & broadcast SSE events outside DB transaction
        probe_log_entry = self._append_probe_log(
            pid=pid,
            lane=lane,
            state_str=probed.state,
            elapsed_ms=snap.elapsed_ms,
            probed_at=now,
            discovery_source=discovery_source,
            product_dict=product_dict,
            fallback_name=probed.name,
        )
        await self.event_bus.publish(
            "probe.completed",
            {
                **probe_log_entry,
                **({"product": product_dict} if product_dict else {}),
            },
        )

        if product_dict is not None and prev_status != probed.state:
            await self.event_bus.publish(
                "product.stock_changed",
                {
                    "pid": pid,
                    "old_status": prev_status,
                    "new_status": probed.state,
                    "stock_status": probed.state,
                    "product": product_dict,
                },
            )

        for evt_payload in created_events:
            await self.event_bus.publish(
                "event.created",
                {"event": evt_payload, **evt_payload},
            )

        # Dispatch queued snipe / dry_run checkout jobs
        dispatched_orders: list[Any] = []
        if snipe_jobs and self.snipe_dispatcher is not None:
            for job_kwargs in snipe_jobs:
                try:
                    order_res = await self.snipe_dispatcher(**job_kwargs)
                    dispatched_orders.append(order_res)
                except Exception:
                    logger.exception("Error dispatching snipe job for PID %s", pid)

        base_prod_fields = (
            dict(product_dict)
            if isinstance(product_dict, dict)
            else {
                "pid": pid,
                "name": probe_log_entry["name"],
                "stock_status": probed.state,
                "value_score": 0,
                "value_grade": "-",
            }
        )
        return {
            **base_prod_fields,
            "seq": probe_log_entry["seq"],
            "lane": probe_log_entry["lane"],
            "lane_label": probe_log_entry["lane_label"],
            "pid": pid,
            "state": probed.state,
            "stock_status": probed.state,
            "probed_at": now,
            "elapsed_ms": snap.elapsed_ms,
            "probed": probed.to_dict(),
            "product": product_dict,
            "dispatched_snipes": len(snipe_jobs),
            "orders": dispatched_orders,
        }

    async def _evaluate_rules_in_session(
        self,
        session: AsyncSession,
        *,
        prod_model: ProductModel,
        prev_status: str | None,
        was_newly_discovered: bool,
        target_url: str,
        now: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        created_events: list[dict[str, Any]] = []
        snipe_jobs: list[dict[str, Any]] = []
        snipe_scheduled_for_pid = False
        pid = prod_model.pid
        evt_repo = EventRepository(session)

        # 1. Single-PID Watch / Snipe Rule
        pid_rule = await PidWatchRuleRepository(session).get_by_pid(pid)
        if pid_rule is not None and pid_rule.status == "armed":
            p_match = match_pid_rule(pid_rule, prod_model)
            channels = json.loads(pid_rule.channels_json or '["telegram","bark","webhook"]')
            if p_match.matched:
                if pid_rule.mode == "watch_only":
                    if prev_status != "in_stock":
                        cycle_info = (
                            f"（推荐账期 {p_match.selected_cycle}: USD {p_match.order_usd}）"
                            if p_match.selected_cycle
                            else ""
                        )
                        evt = await evt_repo.create_event(
                            kind="restock",
                            severity="success",
                            pid=pid,
                            title=f"特殊套餐补货提醒：{prod_model.name} (PID #{pid})",
                            message=(
                                f"单品盯盘命中现货：{prod_model.name}{cycle_info}，"
                                f"性价比评分 {prod_model.value_score} ({prod_model.value_grade})。"
                            ),
                            action_url=target_url,
                            channels=channels,
                            ts=now,
                        )
                        created_events.append(evt.to_dict(include_deliveries=True))
                elif pid_rule.mode in ("dry_run", "auto_buy"):
                    pref_cycles = json.loads(pid_rule.preferred_cycles_json or "[]")
                    custom_opts = json.loads(pid_rule.custom_options_json or "{}")
                    snipe_jobs.append(
                        {
                            "pid": pid,
                            "mode": pid_rule.mode,
                            "trigger_source": "pid_rule",
                            "trigger_rule_id": pid_rule.id,
                            "preferred_cycles": pref_cycles or None,
                            "max_order_usd": (
                                Decimal(str(pid_rule.max_order_usd))
                                if pid_rule.max_order_usd
                                else p_match.order_usd
                            ),
                            "expected_name": pid_rule.expected_name or None,
                            "payment_policy": pid_rule.payment_policy,
                            "custom_options": custom_opts,
                            "channels": channels,
                        }
                    )
                    snipe_scheduled_for_pid = True

        # 2. Multi-Dimensional Value Snipe Rules
        armed_val_rules: list[ValueSnipeRuleModel] = await ValueSnipeRuleRepository(
            session
        ).list_rules(status="armed")

        prod_view = prod_model.to_dict(include_rule=False)
        prod_view["is_new"] = bool(
            was_newly_discovered
            or prod_model.discovery_source in ("frontier", "announcement")
        )

        for v_rule in armed_val_rules:
            if v_rule.matched_orders_count >= v_rule.max_orders:
                continue

            v_match = evaluate_value_rule(v_rule, prod_view, require_in_stock=True)
            v_channels = json.loads(v_rule.channels_json or '["telegram","bark","webhook"]')

            if v_match.matched:
                v_rule.last_eval_note = (
                    f"命中 PID #{pid} ({prod_model.name}): {v_match.selected_cycle} "
                    f"USD {v_match.order_usd} (年化 USD {v_match.annual_usd}, {v_match.value_score}分)"
                )
                v_rule.updated_at = now

                if v_rule.action == "notify_only":
                    if prev_status != "in_stock" or was_newly_discovered:
                        evt = await evt_repo.create_event(
                            kind="new_pid" if was_newly_discovered else "restock",
                            severity="success",
                            pid=pid,
                            title=f"性价比规则「{v_rule.name}」命中：{prod_model.name}",
                            message=(
                                f"命中机型 {prod_model.name} (PID #{pid}) · 账期 {v_match.selected_cycle} "
                                f"实付 USD {v_match.order_usd} / 折算年付 USD {v_match.annual_usd} · "
                                f"评分 {v_match.value_score} ({v_match.value_grade})。"
                            ),
                            action_url=target_url,
                            channels=v_channels,
                            ts=now,
                        )
                        created_events.append(evt.to_dict(include_deliveries=True))
                elif v_rule.action in ("dry_run", "auto_buy") and not snipe_scheduled_for_pid:
                    v_pref_cycles = json.loads(v_rule.preferred_cycles_json or "[]")
                    # Put matched cycle first while retaining rule fallback order
                    ordered_cycles = (
                        [v_match.selected_cycle]
                        + [c for c in v_pref_cycles if c != v_match.selected_cycle]
                        if v_match.selected_cycle
                        else v_pref_cycles
                    )
                    effective_cap = (
                        Decimal(str(v_rule.max_order_usd))
                        if v_rule.max_order_usd
                        else v_match.order_usd
                    )
                    snipe_jobs.append(
                        {
                            "pid": pid,
                            "mode": v_rule.action,
                            "trigger_source": "value_rule",
                            "trigger_rule_id": v_rule.id,
                            "preferred_cycles": ordered_cycles or None,
                            "max_order_usd": effective_cap,
                            "expected_name": None,
                            "payment_policy": v_rule.payment_policy,
                            "custom_options": {},
                            "channels": v_channels,
                        }
                    )
                    snipe_scheduled_for_pid = True

        await session.flush()
        return created_events, snipe_jobs
