"""Cross-platform persistent NodriverBrowserEngine with priority preemption (SPK-01, SPK-04)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
from contextlib import asynccontextmanager
import ctypes
from dataclasses import dataclass, field
import heapq
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup
import nodriver as uc
import psutil
import websockets

from backend.config import Settings
from backend.core.security import mask_email
from backend.core.types import RawPageSnapshot
from backend.infra.browser.adapter import (
    PRIORITY_CHECKOUT,
    PRIORITY_INTERACTIVE,
    PRIORITY_WATCHLIST,
)
from backend.infra.browser.proxy_bridge import LocalProxyBridge
from backend.infra.browser.xvfb import XvfbSupervisor

logger = logging.getLogger(__name__)

_PROFILE_SINGLETON_NAMES = ("SingletonLock", "SingletonSocket", "SingletonCookie")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_CREDIT_RE = re.compile(
    r"(?:credit(?:\s+balance)?|available\s+credit|余额)[^$\d]{0,40}\$?\s*(\d+(?:,\d{3})*(?:\.\d{2}))",
    re.IGNORECASE,
)


def discover_browser_executable(configured_path: str | Path = "") -> Path:
    """Discover Chrome / Edge / Chromium executable across Windows, Linux, and macOS."""
    if configured_path:
        explicit = Path(configured_path).expanduser()
        if explicit.is_file():
            return explicit
        found_explicit = shutil.which(str(configured_path))
        if found_explicit:
            return Path(found_explicit)
        raise FileNotFoundError(
            f"Configured BROWSER_EXECUTABLE_PATH does not exist: {configured_path}"
        )

    candidates: list[Path] = []
    if sys.platform.startswith("win"):
        roots = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        rel_paths = (
            r"Google\Chrome\Application\chrome.exe",
            r"Chromium\Application\chrome.exe",
            r"Microsoft\Edge\Application\msedge.exe",
            r"BraveSoftware\Brave-Browser\Application\brave.exe",
        )
        for root in roots:
            if not root:
                continue
            for rel in rel_paths:
                candidates.append(Path(root) / rel)
        for cmd in ("chrome", "msedge", "chromium"):
            resolved = shutil.which(cmd)
            if resolved:
                candidates.append(Path(resolved))
    elif sys.platform == "darwin":
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            ]
        )
        for cmd in ("google-chrome", "chromium", "msedge"):
            resolved = shutil.which(cmd)
            if resolved:
                candidates.append(Path(resolved))
    else:
        for linux_path in (
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/snap/bin/chromium",
            "/usr/bin/microsoft-edge",
            "/usr/bin/microsoft-edge-stable",
        ):
            candidates.append(Path(linux_path))
        for cmd in (
            "chromium",
            "chromium-browser",
            "google-chrome",
            "google-chrome-stable",
            "microsoft-edge",
        ):
            resolved = shutil.which(cmd)
            if resolved:
                candidates.append(Path(resolved))

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    raise FileNotFoundError(
        "No Chrome, Chromium, or Microsoft Edge executable discovered. "
        "Install Chrome/Chromium or set BROWSER_EXECUTABLE_PATH."
    )


def _extract_pid_from_lock_target(raw_target: str) -> int | None:
    cleaned = raw_target.strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        return int(cleaned)
    if "-" in cleaned:
        _host, _, pid_part = cleaned.rpartition("-")
        if pid_part.isdigit():
            return int(pid_part)
    match = re.search(r"(\d+)\s*$", cleaned)
    if match:
        return int(match.group(1))
    return None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0 or not psutil.pid_exists(pid):
        return False
    try:
        proc = psutil.Process(pid)
        return proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def _format_cdp_exception(exc: BaseException) -> str:
    detail = str(exc).strip()
    exc_name = type(exc).__name__
    if not detail:
        return exc_name
    if detail.startswith(exc_name):
        return detail
    return f"{exc_name}: {detail}"


def _is_uc_connection_open(conn: Any) -> bool:
    """Return True when a nodriver `Connection` has an open WebSocket and an active listener task."""
    ws = getattr(conn, "socket", None)
    if ws is None:
        return False
    if getattr(ws, "close_code", None) is not None:
        return False
    ws_state = getattr(ws, "state", None)
    if ws_state is not None and getattr(ws_state, "name", "") in {"CLOSING", "CLOSED"}:
        return False
    listener = getattr(conn, "_listener_task", None)
    if isinstance(listener, asyncio.Task) and listener.done():
        return False
    return True


async def _drain_subprocess_stream(reader: asyncio.StreamReader) -> None:
    """Continuously drain Chromium stdout/stderr pipes so 64 KiB OS pipe buffers never deadlock."""
    try:
        while True:
            chunk = await reader.read(8192)
            if not chunk:
                break
    except (asyncio.CancelledError, Exception):
        pass


_BROWSER_PROC_KEYWORDS = ("chrome", "chromium", "msedge", "brave")


def find_processes_using_profile(profile_dir: Path) -> list[psutil.Process]:
    """Return alive browser processes whose command line references the given user_data_dir."""
    resolved_norm = os.path.normcase(str(profile_dir.resolve()))
    matches: list[psutil.Process] = []
    current_pid = os.getpid()
    for proc in psutil.process_iter(["pid", "name", "status"]):
        try:
            info = proc.info
            if info["pid"] == current_pid or info["status"] == psutil.STATUS_ZOMBIE:
                continue
            pname = (info.get("name") or "").lower()
            if not any(k in pname for k in _BROWSER_PROC_KEYWORDS):
                continue
            cmdline = proc.cmdline()
            if not cmdline:
                continue
            joined = os.path.normcase(" ".join(cmdline))
            if resolved_norm in joined:
                matches.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return matches


def cleanup_stale_profile_locks(profile_dir: Path) -> list[str]:
    """Detect and safely remove stale SingletonLock/SingletonSocket/SingletonCookie artifacts."""
    if not profile_dir.exists():
        return []

    lock_path = profile_dir / "SingletonLock"
    existing_artifacts = [
        name
        for name in _PROFILE_SINGLETON_NAMES
        if os.path.lexists(str(profile_dir / name))
    ]
    win_lockfile = profile_dir / "lockfile"
    if not existing_artifacts and not win_lockfile.exists():
        return []

    locking_pid: int | None = None
    if os.path.lexists(str(lock_path)):
        if lock_path.is_symlink():
            try:
                locking_pid = _extract_pid_from_lock_target(os.readlink(str(lock_path)))
            except OSError:
                locking_pid = None
        elif lock_path.is_file():
            try:
                content = lock_path.read_text(encoding="utf-8", errors="ignore")
                locking_pid = _extract_pid_from_lock_target(content)
            except OSError:
                locking_pid = None

    active_holders = find_processes_using_profile(profile_dir)
    if locking_pid is not None and _is_pid_alive(locking_pid):
        if any(p.pid == locking_pid for p in active_holders):
            raise RuntimeError(
                f"Browser profile {profile_dir} is actively locked by running PID {locking_pid}"
            )
        try:
            proc_name = psutil.Process(locking_pid).name().lower()
            if any(b in proc_name for b in ("chrome", "chromium", "msedge", "brave")):
                raise RuntimeError(
                    f"Browser profile {profile_dir} is locked by running browser PID {locking_pid}"
                )
        except psutil.Error:
            pass
    elif active_holders:
        pids_str = ", ".join(str(p.pid) for p in active_holders)
        raise RuntimeError(
            f"Browser profile {profile_dir} is currently in use by browser PID(s): {pids_str}"
        )

    removed: list[str] = []
    for name in (*_PROFILE_SINGLETON_NAMES, "lockfile"):
        artifact = profile_dir / name
        if os.path.lexists(str(artifact)):
            try:
                artifact.unlink()
                removed.append(name)
            except OSError as exc:
                logger.warning("Could not remove stale profile lock %s: %s", artifact, exc)

    if removed:
        logger.info(
            "Cleaned stale browser profile locks in %s (dead_pid=%s): %s",
            profile_dir,
            locking_pid,
            removed,
        )
    return removed


class _PriorityBrowserScheduler:
    """Async min-heap priority lock where priority=0 preempts queued priority=1..20 tasks."""

    def __init__(self) -> None:
        self._busy: bool = False
        self._seq: int = 0
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []

    @property
    def is_busy(self) -> bool:
        return self._busy

    @property
    def pending_count(self) -> int:
        return sum(1 for _, _, fut in self._waiters if not fut.done())

    @asynccontextmanager
    async def slot(self, priority: int) -> AsyncIterator[None]:
        if not self._busy and not self._waiters:
            self._busy = True
        else:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[None] = loop.create_future()
            self._seq += 1
            heapq.heappush(self._waiters, (int(priority), self._seq, fut))
            try:
                await fut
            except asyncio.CancelledError:
                if fut.done() and not fut.cancelled():
                    self._release()
                raise

        try:
            yield
        finally:
            self._release()

    def _release(self) -> None:
        while self._waiters:
            _prio, _seq, next_fut = heapq.heappop(self._waiters)
            if not next_fut.done():
                next_fut.set_result(None)
                return
        self._busy = False


@dataclass(slots=True)
class _NavigationCapture:
    status: int | None = None
    cf_ray: str = ""
    doc_url: str = ""
    main_frame_id: str = ""
    seen_loader_ids: set[str] = field(default_factory=set)


_INVOICE_URL_CAPTURE_RE = re.compile(
    r"(https?://[^\s\"'<>]+/viewinvoice\.php\?(?:[^\"'\s<>#]*&)?id=\d+|/?viewinvoice\.php\?(?:[^\"'\s<>#]*&)?id=\d+)",
    re.IGNORECASE,
)


class CheckoutPageContext:
    """Exclusive page/tab interaction handle passed into run_exclusive_checkout(task_fn)."""

    def __init__(
        self,
        engine: NodriverBrowserEngine,
        browser: uc.Browser,
        tab: uc.Tab,
    ) -> None:
        self._engine = engine
        self.browser = browser
        self.tab = tab
        self.base_url = engine.dmit_base_url
        self.last_seen_invoice_url: str = ""

    async def goto(self, url: str, *, timeout_s: float = 20.0) -> RawPageSnapshot:
        """Navigate within the already-acquired exclusive checkout lock."""
        return await self._engine._navigate_and_capture(
            self.tab,
            url,
            timeout_s=timeout_s,
        )

    async def evaluate(self, js_expression: str, *, await_promise: bool = False) -> Any:
        """Evaluate JavaScript on the tab and reliably unwrap primitive falsy values."""
        return await self._engine._eval_js(
            self.tab,
            js_expression,
            await_promise=await_promise,
        )

    async def get_snapshot(self, *, requested_url: str = "") -> RawPageSnapshot:
        """Read current URL, title, and outer HTML of the active checkout tab."""
        return await self._engine._capture_current_tab(
            self.tab,
            requested_url=requested_url,
        )

    async def click(self, selector: str) -> bool:
        """Click the first DOM element matching `selector` via JS click()."""
        escaped = json.dumps(selector)
        result = await self.evaluate(
            f"""(() => {{
                const el = document.querySelector({escaped});
                if (!el) return false;
                el.click();
                return true;
            }})()"""
        )
        return bool(result)

    async def click_and_wait_navigation(
        self,
        selector: str,
        *,
        timeout_s: float = 15.0,
    ) -> bool:
        """Click a submit/link element and wait for resulting navigation (including AJAX-then-redirect) or validation error."""
        await self._engine._ensure_tab_network_enabled(self.tab)
        load_done = asyncio.Event()
        nav_started = False
        doc_response_seen = False

        def _record_maybe_invoice_url(candidate: str) -> None:
            if not candidate:
                return
            m = _INVOICE_URL_CAPTURE_RE.search(candidate)
            if m:
                self.last_seen_invoice_url = m.group(1)

        def _on_request(event: uc.cdp.network.RequestWillBeSent) -> None:
            nonlocal nav_started
            req_url = str(getattr(event.request, "url", "") or "")
            _record_maybe_invoice_url(req_url)
            if event.type_ == uc.cdp.network.ResourceType.DOCUMENT:
                nav_started = True
            redir = getattr(event, "redirect_response", None)
            if redir is not None:
                _record_maybe_invoice_url(str(getattr(redir, "url", "") or ""))
                headers = getattr(redir, "headers", None) or {}
                for hk, hv in headers.items():
                    if str(hk).lower() == "location":
                        _record_maybe_invoice_url(str(hv))

        def _on_response(event: uc.cdp.network.ResponseReceived) -> None:
            nonlocal doc_response_seen
            resp_url = str(getattr(event.response, "url", "") or "")
            _record_maybe_invoice_url(resp_url)
            headers = getattr(event.response, "headers", None) or {}
            for hk, hv in headers.items():
                if str(hk).lower() == "location":
                    _record_maybe_invoice_url(str(hv))
            if event.type_ == uc.cdp.network.ResourceType.DOCUMENT:
                doc_response_seen = True

        def _on_load(_event: uc.cdp.page.LoadEventFired) -> None:
            load_done.set()

        self.tab.add_handler(uc.cdp.network.RequestWillBeSent, _on_request)
        self.tab.add_handler(uc.cdp.network.ResponseReceived, _on_response)
        self.tab.add_handler(uc.cdp.page.LoadEventFired, _on_load)
        try:
            before_url = str(await self.evaluate("window.location.href || ''") or "")
            clicked = await self.click(selector)
            if not clicked:
                return False

            loop = asyncio.get_running_loop()
            started_at = loop.time()
            deadline = started_at + max(0.5, float(timeout_s))

            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(
                        load_done.wait(),
                        timeout=min(0.25, remaining),
                    )
                    # Allow brief settle in case WHMCS completion page triggers an immediate JS redirect
                    await asyncio.sleep(0.15)
                    break
                except TimeoutError:
                    try:
                        probe_raw = await self.evaluate(
                            """JSON.stringify((() => {
                                const href = window.location.href || '';
                                const rs = document.readyState || '';
                                const jqBusy = Boolean(window.jQuery && Number(window.jQuery.active || 0) > 0);
                                let hasErr = false;
                                if (!jqBusy) {
                                    for (const sel of ['#containerProductValidationErrors', '.gateway-errors', '#dmitSshKeyClientError', '#frmCheckout .alert-danger']) {
                                        for (const n of document.querySelectorAll(sel)) {
                                            if (n.id === 'generatePwLengthError' || n.closest('#frmGeneratePassword')) continue;
                                            if (n.classList.contains('hidden') || n.classList.contains('d-none') || n.hasAttribute('hidden')) continue;
                                            const st = window.getComputedStyle(n);
                                            if (st.display === 'none' || st.visibility === 'hidden') continue;
                                            if (n.id === 'containerProductValidationErrors') {
                                                const ul = n.querySelector('#containerProductValidationErrorsList');
                                                if (ul) {
                                                    const hasLi = Array.from(ul.querySelectorAll('li')).some(li => (li.innerText || '').trim().length > 0);
                                                    if (!hasLi) continue;
                                                }
                                            }
                                            if ((n.innerText || '').trim().length > 0) {
                                                hasErr = true;
                                                break;
                                            }
                                        }
                                        if (hasErr) break;
                                    }
                                }
                                return { href, rs, jqBusy, hasErr };
                            })())"""
                        )
                        probe = json.loads(probe_raw) if isinstance(probe_raw, str) and probe_raw else {}
                    except Exception:
                        continue

                    cur_href = str(probe.get("href") or "")
                    cur_rs = str(probe.get("rs") or "")
                    jq_busy = bool(probe.get("jqBusy"))
                    _record_maybe_invoice_url(cur_href)

                    if doc_response_seen and cur_rs == "complete" and not jq_busy:
                        await asyncio.sleep(0.1)
                        break
                    if cur_href and cur_href != before_url and cur_rs == "complete":
                        await asyncio.sleep(0.15)
                        break
                    if (
                        not nav_started
                        and not jq_busy
                        and (loop.time() - started_at) >= 0.45
                        and bool(probe.get("hasErr"))
                    ):
                        break
            return True
        finally:
            self.tab.remove_handler(uc.cdp.network.RequestWillBeSent, _on_request)
            self.tab.remove_handler(uc.cdp.network.ResponseReceived, _on_response)
            self.tab.remove_handler(uc.cdp.page.LoadEventFired, _on_load)

    async def set_value(self, selector: str, value: str) -> bool:
        """Set input/select/textarea value and dispatch both native and jQuery input + change events."""
        sel_json = json.dumps(selector)
        val_json = json.dumps(value)
        result = await self.evaluate(
            f"""(() => {{
                const el = document.querySelector({sel_json});
                if (!el) return false;
                if (el.id === 'dmitSshKey' && el.readOnly) {{
                    const pasteCard = document.querySelector('#dmitSshKeySection .dmit-key-method[data-method="paste"]');
                    if (pasteCard) pasteCard.click();
                    el.readOnly = false;
                }}
                el.value = {val_json};
                if (window.jQuery) {{
                    try {{
                        window.jQuery(el).val({val_json}).trigger('input').trigger('change');
                    }} catch (_e) {{}}
                }}
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                return true;
            }})()"""
        )
        return bool(result)

    async def set_checked(self, selector: str, checked: bool = True) -> bool:
        """Set checkbox/radio checked state supporting both WHMCS jQuery iCheck wrappers and native inputs."""
        sel_json = json.dumps(selector)
        chk_json = "true" if checked else "false"
        icheck_cmd = json.dumps("check" if checked else "uncheck")
        result = await self.evaluate(
            f"""(() => {{
                const el = document.querySelector({sel_json});
                if (!el) return false;
                const want = {chk_json};
                if (window.jQuery && window.jQuery.fn && typeof window.jQuery.fn.iCheck === 'function') {{
                    const $el = window.jQuery(el);
                    const hasWrapper = Boolean(
                        $el.data('iCheck')
                        || (el.parentElement && /icheckbox|iradio/i.test(el.parentElement.className || ''))
                    );
                    if (hasWrapper) {{
                        try {{
                            $el.iCheck({icheck_cmd});
                        }} catch (_e) {{}}
                    }}
                }}
                if (Boolean(el.checked) !== want) {{
                    el.click();
                }}
                if (Boolean(el.checked) !== want) {{
                    el.checked = want;
                    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                }}
                if (want && el.name === 'paymentmethod') {{
                    const container = document.getElementById('paymentGatewaysContainer');
                    if (container) {{
                        container.querySelectorAll('.radio-inline').forEach(span => span.classList.remove('active'));
                        const ownSpan = el.closest('.radio-inline');
                        if (ownSpan) ownSpan.classList.add('active');
                    }}
                }}
                return true;
            }})()"""
        )
        return bool(result)


class NodriverBrowserEngine:
    """Cross-platform persistent `nodriver` browser engine implementing BrowserDriverAdapter."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        user_data_dir: Path | str | None = None,
        executable_path: Path | str = "",
        proxy_url: str | None = None,
        dmit_base_url: str | None = None,
        linux_enable_xvfb: bool | None = None,
        linux_enable_novnc: bool | None = None,
        xvfb_display: str = ":99",
        proxy_bypass_loopback: bool = True,
        cdp_command_timeout_s: float = 5.0,
        cdp_ping_timeout_s: float = 2.5,
        max_consecutive_timeouts_before_restart: int = 2,
    ) -> None:
        cfg = settings
        resolved_profile = (
            Path(user_data_dir)
            if user_data_dir is not None
            else (cfg.browser_profile_dir if cfg is not None else Path("./data/chrome-profile"))
        )
        self.user_data_dir: Path = resolved_profile
        self.configured_executable: str = (
            str(executable_path)
            if executable_path
            else (cfg.BROWSER_EXECUTABLE_PATH if cfg is not None else "")
        )
        self.proxy_url: str = (
            proxy_url
            if proxy_url is not None
            else (cfg.DMIT_PROXY_URL if cfg is not None else "")
        ).strip()
        self.dmit_base_url: str = (
            dmit_base_url
            if dmit_base_url is not None
            else (cfg.DMIT_BASE_URL if cfg is not None else "https://www.dmit.io")
        ).rstrip("/")
        self.linux_enable_xvfb: bool = (
            linux_enable_xvfb
            if linux_enable_xvfb is not None
            else (cfg.LINUX_ENABLE_XVFB if cfg is not None else True)
        )
        self.linux_enable_novnc: bool = (
            linux_enable_novnc
            if linux_enable_novnc is not None
            else (cfg.LINUX_ENABLE_NOVNC if cfg is not None else True)
        )
        self.xvfb_display: str = cfg.XVFB_DISPLAY if cfg is not None else xvfb_display
        self.proxy_bypass_loopback: bool = proxy_bypass_loopback

        self._scheduler = _PriorityBrowserScheduler()
        self._lifecycle_lock = asyncio.Lock()
        self._browser: uc.Browser | None = None
        self._browser_pid: int | None = None
        self._executable_path: Path | None = None
        self._proxy_bridge: LocalProxyBridge | None = None
        self._xvfb: XvfbSupervisor | None = None
        self._network_enabled_tabs: set[str] = set()
        self._cdp_command_timeout_s: float = max(0.1, float(cdp_command_timeout_s))
        self._cdp_ping_timeout_s: float = max(0.1, float(cdp_ping_timeout_s))
        self._max_consecutive_timeouts_before_restart: int = max(
            1,
            int(max_consecutive_timeouts_before_restart),
        )
        self._cdp_unhealthy: bool = False
        self._consecutive_nav_timeouts: int = 0
        self._pipe_drain_tasks: list[asyncio.Task[None]] = []

    @property
    def is_running(self) -> bool:
        browser = self._browser
        if browser is None or self._cdp_unhealthy:
            return False
        if self._browser_pid is None or not _is_pid_alive(self._browser_pid):
            return False
        subproc = getattr(browser, "_process", None)
        rc = getattr(subproc, "returncode", None) if subproc is not None else None
        if isinstance(rc, int):
            return False
        if isinstance(browser, uc.Connection) and not _is_uc_connection_open(browser):
            return False
        return True

    @property
    def browser_pid(self) -> int | None:
        return self._browser_pid

    @property
    def executable_path(self) -> Path | None:
        return self._executable_path

    @property
    def proxy_bridge(self) -> LocalProxyBridge | None:
        return self._proxy_bridge

    def _should_disable_sandbox(self) -> bool:
        if sys.platform.startswith("linux"):
            geteuid = getattr(os, "geteuid", None)
            if callable(geteuid) and geteuid() == 0:
                return True
            if Path("/.dockerenv").exists():
                return True
        return False

    def _start_pipe_drainers(self, subproc: Any) -> None:
        self._pipe_drain_tasks.clear()
        if subproc is None:
            return
        for stream_name in ("stdout", "stderr"):
            stream = getattr(subproc, stream_name, None)
            if isinstance(stream, asyncio.StreamReader):
                self._pipe_drain_tasks.append(
                    asyncio.create_task(
                        _drain_subprocess_stream(stream),
                        name=f"dmit-chromium-{stream_name}-drain",
                    )
                )

    async def _stop_pipe_drainers(self) -> None:
        tasks = list(self._pipe_drain_tasks)
        self._pipe_drain_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _start_locked(self) -> None:
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        cleanup_stale_profile_locks(self.user_data_dir)
        self._executable_path = discover_browser_executable(self.configured_executable)

        if sys.platform.startswith("linux") and self.linux_enable_xvfb:
            self._xvfb = XvfbSupervisor(
                display=self.xvfb_display,
                enable_xvfb=self.linux_enable_xvfb,
            )
            await self._xvfb.start()

        browser_args: list[str] = [
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-session-crashed-bubble",
            "--disable-background-networking",
            "--window-size=1366,900",
        ]
        if sys.platform.startswith("linux"):
            browser_args.append("--disable-dev-shm-usage")

        if self.proxy_url:
            if LocalProxyBridge.requires_bridge(self.proxy_url):
                self._proxy_bridge = LocalProxyBridge(self.proxy_url)
                local_proxy = await self._proxy_bridge.start()
                browser_args.append(f"--proxy-server={local_proxy}")
            else:
                browser_args.append(f"--proxy-server={self.proxy_url}")
            if not self.proxy_bypass_loopback:
                browser_args.append("--proxy-bypass-list=<-loopback>")

        use_sandbox = not self._should_disable_sandbox()
        try:
            browser = await uc.start(
                user_data_dir=str(self.user_data_dir.resolve()),
                headless=False,
                browser_executable_path=str(self._executable_path),
                browser_args=browser_args,
                sandbox=use_sandbox,
                lang="en-US",
            )
        except Exception:
            if self._proxy_bridge is not None:
                await self._proxy_bridge.stop()
                self._proxy_bridge = None
            if self._xvfb is not None:
                await self._xvfb.stop()
                self._xvfb = None
            raise

        self._browser = browser
        subproc = getattr(browser, "_process", None)
        self._browser_pid = getattr(browser, "_process_pid", None) or getattr(
            subproc, "pid", None
        )
        self._start_pipe_drainers(subproc)
        self._cdp_unhealthy = False
        self._consecutive_nav_timeouts = 0
        self._network_enabled_tabs.clear()
        logger.info(
            "Started NodriverBrowserEngine (pid=%s, executable=%s, profile=%s)",
            self._browser_pid,
            self._executable_path,
            self.user_data_dir,
        )

    async def _stop_locked(self) -> None:
        browser = self._browser
        root_pid = self._browser_pid
        self._browser = None
        self._browser_pid = None
        self._cdp_unhealthy = False
        self._consecutive_nav_timeouts = 0
        self._network_enabled_tabs.clear()

        root_proc: psutil.Process | None = None
        child_procs: dict[int, psutil.Process] = {}
        if root_pid is not None and psutil.pid_exists(root_pid):
            try:
                root_proc = psutil.Process(root_pid)
                for child in root_proc.children(recursive=True):
                    child_procs[child.pid] = child
            except psutil.Error:
                root_proc = None
        elif self.user_data_dir.exists():
            for holder in find_processes_using_profile(self.user_data_dir):
                child_procs[holder.pid] = holder

        subproc = getattr(browser, "_process", None) if browser is not None else None
        # Share the grace period across the entire Chromium process tree. The
        # network service can still be writing the profile after the parent exits.
        graceful_deadline = time.monotonic() + 2.0

        if browser is not None:
            try:
                uc.util.get_registered_instances().discard(browser)
            except Exception:
                pass

            # 1. Ask Chromium cleanly via CDP Browser.close() so NetworkService flushes Cookies DB
            try:
                await asyncio.wait_for(
                    browser.send(uc.cdp.browser.close()),
                    timeout=0.35,
                )
            except Exception:
                pass

            # Snapshot any newly-spawned helper children right before teardown
            if root_proc is not None:
                try:
                    for child in root_proc.children(recursive=True):
                        child_procs[child.pid] = child
                except psutil.Error:
                    pass

            targets_raw = getattr(browser, "_targets", None)
            if isinstance(targets_raw, list):
                for target_conn in list(targets_raw):
                    aclose_fn = getattr(target_conn, "aclose", None)
                    if callable(aclose_fn):
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(aclose_fn(), timeout=0.1)

            try:
                await asyncio.wait_for(browser.aclose(), timeout=0.15)
            except Exception:
                pass

        await self._stop_pipe_drainers()

        # Let asyncio reap its own subprocess before falling back to psutil.
        if subproc is not None and subproc.returncode is None:
            try:
                await asyncio.wait_for(
                    subproc.wait(), max(0.0, graceful_deadline - time.monotonic())
                )
            except TimeoutError:
                pass

        processes = list(child_procs.values())
        if root_proc is not None and (subproc is None or subproc.returncode is None):
            processes.append(root_proc)
        if processes:
            _, remaining = await asyncio.to_thread(
                psutil.wait_procs, processes, max(0.0, graceful_deadline - time.monotonic())
            )
            if remaining:
                logger.warning("Forcing shutdown of %d remaining browser process(es)", len(remaining))
            for p in remaining:
                try:
                    p.terminate()
                except psutil.Error:
                    pass
            if remaining:
                _, still_alive = await asyncio.to_thread(psutil.wait_procs, remaining, 0.25)
                for p in still_alive:
                    try:
                        p.kill()
                    except psutil.Error:
                        pass
                if still_alive:
                    await asyncio.to_thread(psutil.wait_procs, still_alive, 1.0)

        if subproc is not None and getattr(subproc, "returncode", 0) is None:
            try:
                await asyncio.wait_for(subproc.wait(), timeout=0.15)
            except Exception:
                pass

        if self._proxy_bridge is not None:
            await self._proxy_bridge.stop()
            self._proxy_bridge = None

        if self._xvfb is not None:
            await self._xvfb.stop()
            self._xvfb = None

    async def start(self) -> None:
        """Start Xvfb (if Linux headless), proxy bridge (if configured), and persistent nodriver."""
        async with self._lifecycle_lock:
            if self.is_running:
                return
            if self._browser is not None or self._browser_pid is not None:
                logger.warning(
                    "Cleaning up unhealthy/disconnected Chromium instance (pid=%s) before start",
                    self._browser_pid,
                )
                await self._stop_locked()
            await self._start_locked()

    async def stop(self) -> None:
        """Gracefully flush cookies & terminate browser + descendant processes within < 3s."""
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def restart(self, *, reason: str = "") -> uc.Browser:
        """Atomically terminate a dead/hung Chromium instance and launch a fresh browser on the same profile."""
        async with self._lifecycle_lock:
            logger.warning(
                "Restarting NodriverBrowserEngine (old_pid=%s%s)",
                self._browser_pid,
                f", reason={reason}" if reason else "",
            )
            await self._stop_locked()
            await self._start_locked()
            assert self._browser is not None
            return self._browser

    async def _ensure_started(self) -> uc.Browser:
        if not self.is_running:
            await self.start()
        assert self._browser is not None
        return self._browser

    async def _attach_tab(self, tab: uc.Tab) -> uc.Tab:
        target_id = str(getattr(getattr(tab, "target", None), "target_id", id(tab)))
        if (
            isinstance(tab, uc.Connection)
            and getattr(tab, "socket", None) is not None
            and not _is_uc_connection_open(tab)
        ):
            self._network_enabled_tabs.discard(target_id)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(tab.aclose(), timeout=0.5)
            tab.socket = None
            tab.session_id = None
        await asyncio.wait_for(tab.attach(), timeout=self._cdp_command_timeout_s)
        return tab

    async def _get_primary_tab(self, browser: uc.Browser) -> uc.Tab:
        await asyncio.wait_for(browser.update_targets(), timeout=self._cdp_command_timeout_s)
        page_tabs: list[uc.Tab] = []
        base_host = (urlsplit(self.dmit_base_url).hostname or "").lower()
        for target in browser.targets:
            t_info = getattr(target, "target", None)
            if getattr(t_info, "type_", None) != "page":
                continue
            t_url = str(getattr(t_info, "url", "") or "").lower()
            if t_url.startswith(("chrome-extension://", "devtools://", "chrome://extensions")):
                continue
            page_tabs.append(target)

        # Prefer tab already on DMIT / configured base host (e.g. user's active manual login tab)
        for tab in page_tabs:
            t_url = str(getattr(getattr(tab, "target", None), "url", "") or "").lower()
            if (base_host and base_host in t_url) or "dmit.io" in t_url:
                return await self._attach_tab(tab)

        if page_tabs:
            return await self._attach_tab(page_tabs[0])
        return await asyncio.wait_for(
            browser.get("about:blank"),
            timeout=self._cdp_command_timeout_s,
        )

    async def _eval_js(
        self,
        tab: uc.Tab,
        expression: str,
        *,
        await_promise: bool = False,
    ) -> Any:
        """Evaluate JS directly over CDP Runtime.evaluate without nodriver's falsy-value bug."""
        remote_obj, exc_details = await tab.send(
            uc.cdp.runtime.evaluate(
                expression=expression,
                user_gesture=True,
                await_promise=await_promise,
                return_by_value=True,
                allow_unsafe_eval_blocked_by_csp=True,
            )
        )
        if exc_details is not None:
            raise RuntimeError(f"JavaScript evaluation error: {exc_details}")
        if remote_obj is None:
            return None
        if remote_obj.type_ == "undefined":
            return None
        return remote_obj.value

    async def _ensure_tab_network_enabled(self, tab: uc.Tab) -> None:
        target_id = str(getattr(getattr(tab, "target", None), "target_id", id(tab)))
        if target_id not in self._network_enabled_tabs:
            await asyncio.wait_for(
                tab.send(uc.cdp.page.enable()),
                timeout=self._cdp_command_timeout_s,
            )
            await asyncio.wait_for(
                tab.send(uc.cdp.network.enable()),
                timeout=self._cdp_command_timeout_s,
            )
            self._network_enabled_tabs.add(target_id)

    async def _probe_cdp_responsive(
        self,
        browser: uc.Browser | None,
        tab: uc.Tab | None = None,
    ) -> bool:
        """Actively ping browser and active tab CDP channels to detect zombie/hung WebSockets."""
        if browser is None or not self.is_running:
            return False
        try:
            await asyncio.wait_for(
                browser.send(uc.cdp.browser.get_version()),
                timeout=self._cdp_ping_timeout_s,
            )
            if tab is not None:
                if isinstance(tab, uc.Connection) and not _is_uc_connection_open(tab):
                    return False
                await asyncio.wait_for(
                    tab.send(uc.cdp.page.stop_loading()),
                    timeout=self._cdp_ping_timeout_s,
                )
                await asyncio.wait_for(
                    self._eval_js(tab, "1"),
                    timeout=self._cdp_ping_timeout_s,
                )
            return True
        except Exception:
            return False

    async def _recover_if_cdp_unhealthy(
        self,
        exc: BaseException,
        browser: uc.Browser | None,
        tab: uc.Tab | None = None,
    ) -> bool:
        """Check whether an error/timeout stems from a dead or hung CDP session; restart Chromium if so."""
        exc_msg_lower = str(exc).lower()
        is_ws_error = (
            isinstance(
                exc,
                (ConnectionError, EOFError, websockets.exceptions.WebSocketException),
            )
            or "websocket" in exc_msg_lower
            or "connection closed" in exc_msg_lower
        )
        should_restart = not self.is_running or is_ws_error
        if not should_restart:
            cdp_ok = await self._probe_cdp_responsive(browser, tab)
            if not cdp_ok:
                should_restart = True
            elif (
                isinstance(exc, TimeoutError)
                and self._consecutive_nav_timeouts >= self._max_consecutive_timeouts_before_restart
            ):
                should_restart = True

        if not should_restart:
            return False

        self._cdp_unhealthy = True
        self._consecutive_nav_timeouts = 0
        await self.restart(reason=_format_cdp_exception(exc))
        return True

    async def _capture_current_tab(
        self,
        tab: uc.Tab,
        *,
        requested_url: str = "",
        http_status: int | None = None,
        cf_ray: str = "",
        elapsed_ms: int = 0,
    ) -> RawPageSnapshot:
        meta_raw = await self._eval_js(
            tab,
            "JSON.stringify({url: window.location.href || '', title: document.title || ''})",
        )
        meta = json.loads(meta_raw) if isinstance(meta_raw, str) and meta_raw else {}
        final_url = str(meta.get("url") or requested_url)
        title = str(meta.get("title") or "")
        html = await tab.get_content()
        return RawPageSnapshot(
            requested_url=requested_url or final_url,
            final_url=final_url,
            http_status=http_status,
            title=title,
            html=html or "",
            elapsed_ms=elapsed_ms,
            cf_ray=cf_ray,
        )

    async def _navigate_and_capture(
        self,
        tab: uc.Tab,
        url: str,
        *,
        timeout_s: float = 20.0,
    ) -> RawPageSnapshot:
        start_ns = time.perf_counter_ns()
        await self._ensure_tab_network_enabled(tab)

        capture = _NavigationCapture()
        load_done = asyncio.Event()

        def _on_response(event: uc.cdp.network.ResponseReceived) -> None:
            if event.type_ != uc.cdp.network.ResourceType.DOCUMENT:
                return
            if (
                capture.main_frame_id
                and event.frame_id is not None
                and str(event.frame_id) != capture.main_frame_id
            ):
                return
            loader_str = str(event.loader_id) if event.loader_id is not None else ""
            if capture.seen_loader_ids and loader_str not in capture.seen_loader_ids:
                return
            capture.status = int(event.response.status)
            capture.doc_url = str(event.response.url or "")
            headers = event.response.headers or {}
            for hk, hv in headers.items():
                if str(hk).lower() == "cf-ray":
                    capture.cf_ray = str(hv)
                    break

        def _on_load(_event: uc.cdp.page.LoadEventFired) -> None:
            load_done.set()

        tab.add_handler(uc.cdp.network.ResponseReceived, _on_response)
        tab.add_handler(uc.cdp.page.LoadEventFired, _on_load)
        try:
            async with asyncio.timeout(timeout_s):
                nav_result = await tab.send(uc.cdp.page.navigate(url))
                if isinstance(nav_result, tuple) and len(nav_result) > 0 and nav_result[0] is not None:
                    capture.main_frame_id = str(nav_result[0])
                loader_id = nav_result[1] if isinstance(nav_result, tuple) and len(nav_result) > 1 else None
                if loader_id is not None:
                    capture.seen_loader_ids.add(str(loader_id))

                # Wait for Page.loadEventFired or readyState == complete
                poll_deadline = asyncio.get_running_loop().time() + min(timeout_s, 15.0)
                while not load_done.is_set():
                    remaining = poll_deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(
                            load_done.wait(),
                            timeout=min(0.15, remaining),
                        )
                        break
                    except TimeoutError:
                        try:
                            state = await self._eval_js(
                                tab,
                                "JSON.stringify({rs: document.readyState, href: location.href})",
                            )
                            parsed = json.loads(state) if isinstance(state, str) else {}
                            if (
                                parsed.get("rs") == "complete"
                                and parsed.get("href") != "about:blank"
                                and (capture.status is not None or url == "about:blank")
                            ):
                                break
                        except Exception:
                            continue

                # If WHMCS configuration form is present, ensure order summary / title has finished rendering
                try:
                    for _ in range(4):
                        ready_spec = await self._eval_js(
                            tab,
                            """(() => {
                                const f = document.getElementById('frmConfigureProduct');
                                if (!f) return true;
                                const hasStatic = Boolean(
                                    document.querySelector('.cart-products-title, .product-title, .products-desc-item, .product-info')
                                );
                                if (hasStatic) return true;
                                const pt = document.getElementById('producttotal');
                                return Boolean(pt && (pt.innerText || '').trim().length > 0);
                            })()""",
                        )
                        if ready_spec:
                            break
                        await asyncio.sleep(0.25)
                except Exception:
                    pass
        except TimeoutError as exc:
            raise TimeoutError(
                f"Browser CDP navigation to {url} timed out after {timeout_s:.1f}s"
            ) from exc
        finally:
            tab.remove_handler(uc.cdp.network.ResponseReceived, _on_response)
            tab.remove_handler(uc.cdp.page.LoadEventFired, _on_load)

        elapsed_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        snapshot_timeout = max(self._cdp_command_timeout_s, min(timeout_s, 15.0))
        try:
            return await asyncio.wait_for(
                self._capture_current_tab(
                    tab,
                    requested_url=url,
                    http_status=capture.status,
                    cf_ray=capture.cf_ray,
                    elapsed_ms=elapsed_ms,
                ),
                timeout=snapshot_timeout,
            )
        except TimeoutError as exc:
            raise TimeoutError(
                f"Browser CDP snapshot capture for {url} timed out after {snapshot_timeout:.1f}s"
            ) from exc

    async def fetch_page(
        self,
        url: str,
        *,
        priority: int = PRIORITY_WATCHLIST,
        timeout_s: float = 20.0,
    ) -> RawPageSnapshot:
        """Fetch a single rendered page through persistent nodriver at the given priority."""
        async with self._scheduler.slot(priority):
            for attempt in range(2):
                browser: uc.Browser | None = None
                tab: uc.Tab | None = None
                try:
                    browser = await self._ensure_started()
                    tab = await self._get_primary_tab(browser)
                    snap = await self._navigate_and_capture(tab, url, timeout_s=timeout_s)
                    self._consecutive_nav_timeouts = 0
                    return snap
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if isinstance(exc, TimeoutError):
                        self._consecutive_nav_timeouts += 1
                    restarted = await self._recover_if_cdp_unhealthy(exc, browser, tab)
                    if restarted and attempt == 0:
                        logger.info(
                            "Retrying fetch_page(%s) on newly restarted Chromium instance",
                            url,
                        )
                        continue
                    raise
            raise RuntimeError(f"Unreachable retry exhaustion in fetch_page({url})")

    async def run_exclusive_checkout(
        self,
        task_fn: Callable[[CheckoutPageContext], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """Preempt queued probes at priority=0 and run multi-step checkout atomically."""
        async with self._scheduler.slot(PRIORITY_CHECKOUT):
            browser: uc.Browser | None = None
            tab: uc.Tab | None = None
            for attempt in range(2):
                try:
                    browser = await self._ensure_started()
                    tab = await self._get_primary_tab(browser)
                    await self._ensure_tab_network_enabled(tab)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if isinstance(exc, TimeoutError):
                        self._consecutive_nav_timeouts += 1
                    restarted = await self._recover_if_cdp_unhealthy(exc, browser, tab)
                    if restarted and attempt == 0:
                        logger.info("Retrying exclusive checkout pre-flight after Chromium restart")
                        continue
                    raise

            assert browser is not None and tab is not None
            ctx = CheckoutPageContext(self, browser, tab)
            try:
                result = await task_fn(ctx)
                self._consecutive_nav_timeouts = 0
                return dict(result) if isinstance(result, dict) else {"result": result}
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if isinstance(exc, TimeoutError):
                    self._consecutive_nav_timeouts += 1
                await self._recover_if_cdp_unhealthy(exc, browser, tab)
                raise

    def _resolve_target_url(self, url_or_path: str) -> str:
        if url_or_path.startswith("/"):
            return f"{self.dmit_base_url}{url_or_path}"
        parsed = urlsplit(url_or_path)
        if parsed.hostname in {"www.dmit.io", "dmit.io"} and self.dmit_base_url:
            base = urlsplit(self.dmit_base_url)
            return urlunsplit(
                (
                    base.scheme,
                    base.netloc,
                    parsed.path,
                    parsed.query,
                    parsed.fragment,
                )
            )
        return url_or_path

    async def inspect_account(self) -> dict[str, Any]:
        """Inspect DMIT clientarea login status, masked email, credit balance, and cart count."""
        from backend.domain.parser import (
            classify_pid_page,
            parse_cart_view,
            parse_clientarea_account,
        )

        details_url = f"{self.dmit_base_url}/clientarea.php?action=details&language=english"
        snap = await self.fetch_page(details_url, priority=PRIORITY_INTERACTIVE)

        gate_check = classify_pid_page(0, snap)
        if gate_check.state == "gated":
            return {
                "health_status": "challenge_gated",
                "logged_in": False,
                "masked_email": "",
                "credit_balance_usd": None,
                "cart_item_count": 0,
                "cf_ray": gate_check.cf_ray or snap.cf_ray,
                "gate_reason": gate_check.gate_reason,
                "final_url": snap.final_url,
            }

        acct = parse_clientarea_account(snap.html)
        if acct.is_gated:
            return {
                "health_status": "challenge_gated",
                "logged_in": False,
                "masked_email": "",
                "credit_balance_usd": None,
                "cart_item_count": 0,
                "cf_ray": snap.cf_ray,
                "gate_reason": "clientarea_gated",
                "final_url": snap.final_url,
            }

        if not acct.is_logged_in:
            cart_snap = await self.fetch_page(
                f"{self.dmit_base_url}/cart.php?a=view&language=english",
                priority=PRIORITY_INTERACTIVE,
            )
            cart_gate = classify_pid_page(0, cart_snap)
            if cart_gate.state == "gated":
                return {
                    "health_status": "challenge_gated",
                    "logged_in": False,
                    "masked_email": "",
                    "credit_balance_usd": None,
                    "cart_item_count": 0,
                    "cf_ray": cart_gate.cf_ray or cart_snap.cf_ray,
                    "gate_reason": cart_gate.gate_reason,
                    "final_url": cart_snap.final_url,
                }
            return {
                "health_status": "login_expired",
                "logged_in": False,
                "masked_email": "",
                "credit_balance_usd": None,
                "cart_item_count": 0,
                "cf_ray": snap.cf_ray,
                "final_url": snap.final_url,
            }

        masked = acct.masked_email or ""
        credit_dec = acct.credit_balance_usd

        # WHMCS templates often render USD credit balance on the main /clientarea.php overview rather than action=details
        if credit_dec is None or not masked:
            overview_snap = await self.fetch_page(
                f"{self.dmit_base_url}/clientarea.php?language=english",
                priority=PRIORITY_INTERACTIVE,
            )
            overview_gate = classify_pid_page(0, overview_snap)
            if overview_gate.state != "gated":
                overview_acct = parse_clientarea_account(overview_snap.html)
                if credit_dec is None and overview_acct.credit_balance_usd is not None:
                    credit_dec = overview_acct.credit_balance_usd
                if not masked and overview_acct.masked_email:
                    masked = overview_acct.masked_email

        cart_snap = await self.fetch_page(
            f"{self.dmit_base_url}/cart.php?a=view&language=english",
            priority=PRIORITY_INTERACTIVE,
        )
        cart_gate = classify_pid_page(0, cart_snap)
        if cart_gate.state == "gated":
            return {
                "health_status": "challenge_gated",
                "logged_in": False,
                "masked_email": "",
                "credit_balance_usd": None,
                "cart_item_count": 0,
                "cf_ray": cart_gate.cf_ray or cart_snap.cf_ray,
                "gate_reason": cart_gate.gate_reason,
                "final_url": cart_snap.final_url,
            }
        cart_parsed = parse_cart_view(cart_snap.html)

        return {
            "health_status": "healthy",
            "logged_in": True,
            "masked_email": masked,
            "credit_balance_usd": str(credit_dec) if credit_dec is not None else None,
            "cart_item_count": cart_parsed.total_quantity,
            "cf_ray": snap.cf_ray,
            "final_url": snap.final_url,
        }

    async def open_visible_takeover(
        self,
        target_url: str = "https://www.dmit.io/clientarea.php",
    ) -> str:
        """Open target_url in the persistent browser and surface local window or Linux noVNC mode."""
        resolved_url = self._resolve_target_url(target_url)
        async with self._scheduler.slot(PRIORITY_INTERACTIVE):
            for attempt in range(2):
                browser: uc.Browser | None = None
                tab: uc.Tab | None = None
                try:
                    browser = await self._ensure_started()
                    tab = await self._get_primary_tab(browser)
                    await self._navigate_and_capture(tab, resolved_url, timeout_s=20.0)
                    self._consecutive_nav_timeouts = 0
                    try:
                        await asyncio.wait_for(
                            tab.bring_to_front(),
                            timeout=self._cdp_command_timeout_s,
                        )
                    except Exception:
                        pass
                    if sys.platform.startswith("win") and self._browser_pid is not None:
                        _bring_windows_pid_to_foreground(self._browser_pid)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if isinstance(exc, TimeoutError):
                        self._consecutive_nav_timeouts += 1
                    restarted = await self._recover_if_cdp_unhealthy(exc, browser, tab)
                    if restarted and attempt == 0:
                        logger.info(
                            "Retrying open_visible_takeover(%s) on newly restarted Chromium instance",
                            resolved_url,
                        )
                        continue
                    raise

        if sys.platform.startswith("linux") and self.linux_enable_novnc:
            return "novnc"
        return "local_window"


def _bring_windows_pid_to_foreground(root_pid: int) -> None:
    """Best-effort Win32 foreground activation for local Windows interactive takeover."""
    if not sys.platform.startswith("win"):
        return
    try:
        target_pids = {root_pid}
        if psutil.pid_exists(root_pid):
            for child in psutil.Process(root_pid).children(recursive=True):
                target_pids.add(child.pid)

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _callback(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in target_pids:
                SW_RESTORE = 9
                user32.ShowWindow(hwnd, SW_RESTORE)
                user32.SetForegroundWindow(hwnd)
                return False
            return True

        user32.EnumWindows(WNDENUMPROC(_callback), 0)
    except Exception:
        logger.debug("Win32 foreground activation skipped", exc_info=True)
