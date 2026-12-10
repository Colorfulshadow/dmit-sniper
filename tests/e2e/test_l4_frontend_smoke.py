"""L4 Real-Browser Responsive, Dual-Theme Contrast, Security & SSE <1.0s Live-Sync Smoke Test (`REQ-13`, `AC-13.1`~`AC-13.2`).

Launches real `uvicorn` hosting `backend.main:create_app` (wired 100% offline to loopback `MockWhmcsServer`
on `127.0.0.1`, ZERO external or real `dmit.io` requests) and drives a real `nodriver` Chrome/Chromium client:
1. Verifies `GET /health` -> `200 OK` (`db == "ok"`, `browser == "healthy"`).
2. Logs in interactively through React `LoginPage` (`/api/v1/auth/login` HttpOnly session cookie).
3. Verifies live SSE (`GET /api/v1/stream`) `< 1.0s` zero-reload DOM card update on `/` when an external
   `POST /api/v1/products/186/probe` triggers a real backend `nodriver` probe against `MockWhmcsServer` (`AC-13.1`).
4. Exercises `Ctrl+K` Command Palette, Frontier Sniffer Drawer (`POST /api/v1/frontier/scan`), modal `ConfirmDialog`
   (zero `window.confirm`), Value Rule Two-Column Live Simulation (`< 200ms`), and all 5 SPA routes
   (`/`, `/rules`, `/orders`, `/events`, `/settings`).
5. Audits both **Dark** and **Light** themes at **`1440x900`** desktop and **`390x844`** mobile viewports:
   - `document.documentElement.scrollWidth <= window.innerWidth` (0 horizontal overflow);
   - WCAG 2.1 computed foreground/background contrast ratio `>= 4.5:1` (`AC-13.2`);
   - 0 JS runtime exceptions / console errors (`AC-13.2`);
   - 0 external network origin requests (`AC-13.2`, `DEC-04`);
   - 0 orphan browser processes left behind after teardown (`SPK-04`).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from decimal import Decimal
import json
import os
from pathlib import Path
import socket
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
import nodriver as uc
import pytest
import uvicorn

from backend.config import Settings
from backend.infra.browser import NodriverBrowserEngine, find_processes_using_profile
from backend.main import create_app
from tests.mock_whmcs import MockWhmcsServer


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _eval_ui(
    tab: uc.Tab,
    expression: str,
    *,
    await_promise: bool = False,
) -> Any:
    """Evaluate JS on the UI tab over CDP with CSP bypass for test assertions."""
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
        raise RuntimeError(f"UI JS evaluation error: {exc_details}")
    if remote_obj is None:
        return None
    return remote_obj.value


async def _wait_until(
    predicate: Callable[[], Any],
    *,
    timeout_s: float = 12.0,
    interval_s: float = 0.05,
    description: str = "UI condition",
) -> Any:
    deadline = time.perf_counter() + timeout_s
    last_val: Any = None
    while time.perf_counter() < deadline:
        res = predicate()
        if asyncio.iscoroutine(res):
            res = await res
        last_val = res
        if res:
            return res
        await asyncio.sleep(interval_s)
    raise AssertionError(f"Timed out after {timeout_s:.1f}s waiting for {description} (last={last_val!r})")


async def _set_react_input(tab: uc.Tab, selector: str, value: str) -> bool:
    """Set controlled React 19 <input> value via native HTMLInputElement prototype setter."""
    sel_json = json.dumps(selector)
    val_json = json.dumps(value)
    return bool(
        await _eval_ui(
            tab,
            f"""(() => {{
                const el = document.querySelector({sel_json});
                if (!el) return false;
                el.focus();
                const proto = window.HTMLInputElement.prototype;
                const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                if (desc && desc.set) {{
                    desc.set.call(el, {val_json});
                }} else {{
                    el.value = {val_json};
                }}
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                return true;
            }})()""",
        )
    )


async def _click_button_containing(
    tab: uc.Tab,
    text_fragment: str,
    *,
    root_selector: str = "document",
) -> bool:
    frag_json = json.dumps(text_fragment)
    root_expr = (
        "document"
        if root_selector == "document"
        else f"document.querySelector({json.dumps(root_selector)})"
    )
    return bool(
        await _eval_ui(
            tab,
            f"""(() => {{
                const root = {root_expr};
                if (!root) return false;
                const candidates = Array.from(root.querySelectorAll('button, a[href], [role="switch"]'));
                const hit = candidates.find((el) => {{
                    const txt = (el.textContent || '').trim();
                    const aria = (el.getAttribute('aria-label') || '').trim();
                    const title = (el.getAttribute('title') || '').trim();
                    const rect = el.getBoundingClientRect();
                    const visible = rect.width > 0 && rect.height > 0;
                    return visible && (txt.includes({frag_json}) || aria.includes({frag_json}) || title.includes({frag_json}));
                }});
                if (!hit) return false;
                hit.click();
                return true;
            }})()""",
        )
    )


async def _set_viewport(tab: uc.Tab, width: int, height: int) -> None:
    is_mobile = width < 768
    await tab.send(
        uc.cdp.emulation.set_device_metrics_override(
            width=width,
            height=height,
            device_scale_factor=1.0,
            mobile=is_mobile,
            screen_width=width,
            screen_height=height,
        )
    )
    await asyncio.sleep(0.15)


async def _ensure_theme(tab: uc.Tab, target_theme: str) -> None:
    assert target_theme in {"dark", "light"}
    for _ in range(4):
        is_dark = bool(
            await _eval_ui(tab, "document.documentElement.classList.contains('dark')")
        )
        current = "dark" if is_dark else "light"
        if current == target_theme:
            await asyncio.sleep(0.1)
            return
        clicked = await _eval_ui(
            tab,
            """(() => {
                const btn = document.querySelector('button[aria-label*="浅色模式"], button[aria-label*="深色模式"], button[aria-label*="切换深浅主题"]');
                if (!btn) return false;
                btn.click();
                return true;
            })()""",
        )
        assert clicked, "Theme toggle button not found in DOM"
        await asyncio.sleep(0.12)
    is_dark_final = bool(
        await _eval_ui(tab, "document.documentElement.classList.contains('dark')")
    )
    assert ("dark" if is_dark_final else "light") == target_theme


async def _audit_overflow_and_wcag_contrast(
    tab: uc.Tab,
    *,
    expected_width: int,
    theme_label: str,
    route_label: str,
) -> dict[str, Any]:
    """Assert 0 horizontal overflow and >= 4.5:1 computed foreground/background WCAG contrast."""
    metrics = await _eval_ui(
        tab,
        """(() => {
            const innerWidth = window.innerWidth;
            const scrollWidth = document.documentElement.scrollWidth;
            const bodyScrollWidth = document.body ? document.body.scrollWidth : 0;

            const canvas = document.createElement('canvas');
            canvas.width = 1;
            canvas.height = 1;
            const ctx = canvas.getContext('2d', { willReadFrequently: true });

            function resolveBgChain(el) {
                const chain = [];
                let cur = el;
                while (cur && cur.nodeType === 1) {
                    const bg = window.getComputedStyle(cur).backgroundColor;
                    if (bg && bg !== 'transparent' && bg !== 'rgba(0, 0, 0, 0)') {
                        chain.unshift(bg);
                    }
                    cur = cur.parentElement;
                }
                const isDark = document.documentElement.classList.contains('dark');
                ctx.clearRect(0, 0, 1, 1);
                ctx.fillStyle = isDark ? '#090d16' : '#f8fafc';
                ctx.fillRect(0, 0, 1, 1);
                for (const bg of chain) {
                    ctx.fillStyle = bg;
                    ctx.fillRect(0, 0, 1, 1);
                }
                const d = ctx.getImageData(0, 0, 1, 1).data;
                return [d[0], d[1], d[2]];
            }

            function resolveFgOverBg(fgCss, bgRgb) {
                ctx.clearRect(0, 0, 1, 1);
                ctx.fillStyle = `rgb(${bgRgb[0]}, ${bgRgb[1]}, ${bgRgb[2]})`;
                ctx.fillRect(0, 0, 1, 1);
                ctx.fillStyle = fgCss;
                ctx.fillRect(0, 0, 1, 1);
                const d = ctx.getImageData(0, 0, 1, 1).data;
                return [d[0], d[1], d[2]];
            }

            function luminance([r, g, b]) {
                const lin = [r, g, b].map((v) => {
                    const c = v / 255;
                    return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
                });
                return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
            }

            function contrastRatio(rgb1, rgb2) {
                const l1 = luminance(rgb1);
                const l2 = luminance(rgb2);
                return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
            }

            const selectors = [
                { name: 'body', el: document.body },
                { name: 'main_h1', el: document.querySelector('main h1') },
                { name: 'card_heading', el: document.querySelector('main h2, main h3') },
                { name: 'secondary_copy', el: document.querySelector('main .text-fg-secondary') },
            ];

            const samples = [];
            for (const item of selectors) {
                if (!item.el) continue;
                const fgCss = window.getComputedStyle(item.el).color;
                const bgRgb = resolveBgChain(item.el);
                const fgRgb = resolveFgOverBg(fgCss, bgRgb);
                const ratio = Number(contrastRatio(fgRgb, bgRgb).toFixed(2));
                samples.push({
                    name: item.name,
                    ratio,
                    fgRgb,
                    bgRgb,
                });
            }

            return {
                innerWidth,
                scrollWidth,
                bodyScrollWidth,
                samples,
            };
        })()""",
    )
    assert isinstance(metrics, dict)
    assert metrics["innerWidth"] == expected_width, (
        f"[{theme_label} {route_label}] expected innerWidth={expected_width}, got {metrics['innerWidth']}"
    )
    assert metrics["scrollWidth"] <= metrics["innerWidth"], (
        f"[{theme_label} {route_label} @{expected_width}px] horizontal overflow detected: "
        f"scrollWidth={metrics['scrollWidth']} > innerWidth={metrics['innerWidth']}"
    )
    samples = metrics["samples"]
    assert len(samples) >= 2, f"[{theme_label} {route_label}] insufficient text samples: {samples}"
    for sample in samples:
        assert sample["ratio"] >= 4.5, (
            f"[{theme_label} {route_label} @{expected_width}px] WCAG AA contrast failure on "
            f"{sample['name']}: {sample['ratio']}:1 < 4.5:1 (fg={sample['fgRgb']}, bg={sample['bgRgb']})"
        )
    return metrics


async def _capture_png_screenshot(tab: uc.Tab, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    b64_png = await tab.send(uc.cdp.page.capture_screenshot(format_="png"))
    raw_bytes = base64.b64decode(b64_png)
    assert raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"), "Invalid PNG header from CDP screenshot"
    assert len(raw_bytes) > 5_000, f"Screenshot suspiciously small: {len(raw_bytes)} bytes"
    output_path.write_bytes(raw_bytes)


@pytest.mark.asyncio
async def test_l4_frontend_real_browser_dual_theme_responsive_and_sse_live_update(
    tmp_path: Path,
) -> None:
    """Full L4 real-uvicorn + real-nodriver frontend smoke test (`REQ-13`, `AC-13.1`, `AC-13.2`)."""
    whmcs = MockWhmcsServer()
    whmcs_url = await whmcs.start()

    # Configure offline WHMCS fixtures: logged-in account + PID 186 MALIBU in stock + Frontier PID 219 pre-created
    whmcs.logged_in = True
    whmcs.account_email = "alice@example.com"
    whmcs.credit_balance_usd = Decimal("88.50")
    whmcs.set_pid_in_stock(
        186,
        name="LAX.AN4.Pro.MALIBU",
        raw_specs="1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        cycle_prices={"annually": "49.90", "biennially": "99.80"},
        config_options={"configoption[1]": [("debian12", "Debian 12")]},
    )
    whmcs.set_pid_out_of_stock(219)
    whmcs.set_pid_not_found(220)

    app_port = _allocate_loopback_port()
    app_origin = f"http://127.0.0.1:{app_port}"
    admin_password = "L4SmokeAdminPass!2026"
    api_token = "l4_internal_probe_bearer_token_2026"

    server_data_dir = tmp_path / "l4_server_data"
    server_profile_dir = server_data_dir / "chrome-profile"
    ui_profile_dir = tmp_path / "l4_ui_client_profile"

    screenshot_dir = Path(
        os.environ.get("L4_SCREENSHOT_DIR", str(tmp_path / "screenshots"))
    )

    cfg = Settings(
        APP_HOST="127.0.0.1",
        APP_PORT=app_port,
        DATA_DIR=server_data_dir,
        BROWSER_USER_DATA_DIR=server_profile_dir,
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD=admin_password,
        API_BEARER_TOKEN=api_token,
        DMIT_BASE_URL=whmcs_url,
        ENABLE_LIVE_ORDERS=False,
        SNIPE_POLL_SECONDS=120,
        WATCHLIST_POLL_SECONDS=180,
        ANNOUNCEMENT_POLL_SECONDS=300,
        CATALOG_POLL_SECONDS=1800,
        BROWSER_AUTO_START=True,
        SCHEDULER_AUTO_START=True,
        NOTIFICATION_HUB_AUTO_START=True,
        TELEGRAM_AUTO_START=False,
    )

    app = create_app(cfg)
    uvi_config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=app_port,
        log_level="warning",
        timeout_graceful_shutdown=2,
    )
    uvi_server = uvicorn.Server(uvi_config)
    server_task: asyncio.Task[None] | None = asyncio.create_task(uvi_server.serve())

    ui_browser = NodriverBrowserEngine(
        user_data_dir=ui_profile_dir,
        dmit_base_url="",
    )

    console_errors: list[str] = []
    runtime_exceptions: list[str] = []
    external_requests: list[str] = []

    try:
        # 1. Wait for real Uvicorn + lifespan browser engine to pass GET /health -> 200 OK
        async with httpx.AsyncClient(base_url=app_origin, timeout=15.0) as api_client:
            health_json: dict[str, Any] = {}
            for _ in range(80):
                try:
                    resp = await api_client.get("/health")
                    if resp.status_code == 200:
                        body = resp.json()
                        if body.get("ok") is True and body.get("browser") == "healthy":
                            health_json = body
                            break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.15)

            assert health_json.get("ok") is True, f"/health did not become ready: {health_json}"
            assert health_json.get("db") == "ok"
            assert health_json.get("browser") == "healthy"

            # Warm up backend nodriver session snapshot against local MockWhmcsServer
            verify_resp = await api_client.post(
                "/api/v1/browser/verify",
                headers={"Authorization": f"Bearer {api_token}"},
            )
            assert verify_resp.status_code == 200, verify_resp.text

            # 2. Launch real UI client nodriver, clear any distro default startup page, & attach CDP monitors
            await ui_browser.start()
            raw_browser = await ui_browser._ensure_started()
            tab = await ui_browser._get_primary_tab(raw_browser)
            await tab.get("about:blank")
            await asyncio.sleep(0.15)

            await tab.send(uc.cdp.network.enable())
            await tab.send(uc.cdp.runtime.enable())
            await tab.send(uc.cdp.log.enable())

            def _on_request(evt: uc.cdp.network.RequestWillBeSent) -> None:
                req_url = evt.request.url or ""
                if req_url.startswith(
                    (
                        "data:",
                        "blob:",
                        "about:",
                        "chrome:",
                        "chrome-untrusted:",
                        "chrome-extension:",
                        "devtools:",
                    )
                ):
                    return
                parsed = urlsplit(req_url)
                if parsed.hostname and parsed.hostname not in {"127.0.0.1", "localhost"}:
                    external_requests.append(req_url)

            def _on_exception(evt: uc.cdp.runtime.ExceptionThrown) -> None:
                details = evt.exception_details
                runtime_exceptions.append(f"{details.text}: {details.exception}")

            def _on_console(evt: uc.cdp.runtime.ConsoleAPICalled) -> None:
                if str(evt.type_).lower() == "error":
                    rendered = " ".join(
                        str(arg.value if arg.value is not None else arg.description or "")
                        for arg in evt.args
                    )
                    console_errors.append(rendered)

            def _on_log(evt: uc.cdp.log.EntryAdded) -> None:
                entry = evt.entry
                if str(entry.level).lower() == "error":
                    url_part = entry.url or ""
                    # Ignore harmless favicon 404s if any; flag everything else
                    if "favicon.ico" not in url_part:
                        console_errors.append(f"[{entry.source}] {entry.text} ({url_part})")

            tab.add_handler(uc.cdp.network.RequestWillBeSent, _on_request)
            tab.add_handler(uc.cdp.runtime.ExceptionThrown, _on_exception)
            tab.add_handler(uc.cdp.runtime.ConsoleAPICalled, _on_console)
            tab.add_handler(uc.cdp.log.EntryAdded, _on_log)

            # Set desktop 1440x900 viewport and navigate to LoginPage
            await _set_viewport(tab, 1440, 900)
            await tab.get(f"{app_origin}/")

            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    "Boolean(document.querySelector('#login-username') && document.querySelector('#login-password'))",
                ),
                description="LoginPage inputs",
            )

            # 3. Log in through React LoginPage
            assert await _set_react_input(tab, "#login-username", "admin")
            assert await _set_react_input(tab, "#login-password", admin_password)
            assert await _click_button_containing(tab, "登录控制台")

            # Wait for SpecialPidsPage (/) + SSE live stream connected
            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    """(() => {
                        const h1 = document.querySelector('main h1');
                        const sseOk = (document.body.textContent || '').includes('SSE 实时流在线');
                        const has186 = (document.body.textContent || '').includes('PID #186');
                        return Boolean(h1 && h1.textContent.includes('特殊 PID 直连盯盘池') && sseOk && has186);
                    })()""",
                ),
                description="SpecialPidsPage + SSE connected + PID #186 rendered",
            )

            # Confirm PID 186 starts unprobed ("待首次探测") and install reload sentinel
            initial_card_text = await _eval_ui(
                tab,
                """(() => {
                    window.__l4_no_reload_sentinel = 'spa_alive_2026';
                    const cards = Array.from(document.querySelectorAll('main article'));
                    const c186 = cards.find((c) => (c.textContent || '').includes('PID #186'));
                    return c186 ? c186.textContent : '';
                })()""",
            )
            assert "待首次探测" in str(initial_card_text), f"Expected initial unknown badge, got: {initial_card_text}"

            # 4. AC-13.1: Trigger live backend probe (`POST /api/v1/products/186/probe`) WITHOUT page reload
            # and measure exact SSE -> DOM card update latency (< 1.0s)
            dom_updated_at: float | None = None

            async def _watch_pid186_dom_update() -> str:
                nonlocal dom_updated_at
                deadline = time.perf_counter() + 5.0
                while time.perf_counter() < deadline:
                    txt = await _eval_ui(
                        tab,
                        """(() => {
                            const cards = Array.from(document.querySelectorAll('main article'));
                            const c186 = cards.find((c) => (c.textContent || '').includes('PID #186'));
                            if (!c186) return '';
                            const t = c186.textContent || '';
                            if (t.includes('现货可买') && /\\d+ms/.test(t)) {
                                return t;
                            }
                            return '';
                        })()""",
                    )
                    if txt:
                        dom_updated_at = time.perf_counter()
                        return str(txt)
                    await asyncio.sleep(0.015)
                raise AssertionError("PID #186 DOM card did not update stock badge & latency via SSE")

            watcher_task = asyncio.create_task(_watch_pid186_dom_update())
            probe_resp = await api_client.post(
                "/api/v1/products/186/probe",
                headers={"Authorization": f"Bearer {api_token}"},
            )
            probe_completed_at = time.perf_counter()
            assert probe_resp.status_code == 200, probe_resp.text

            updated_card_text = await watcher_task
            assert dom_updated_at is not None
            sse_dom_update_latency_s = max(0.0, dom_updated_at - probe_completed_at)
            assert sse_dom_update_latency_s < 1.0, (
                f"AC-13.1 violation: SSE DOM update took {sse_dom_update_latency_s:.3f}s >= 1.0s"
            )
            assert "现货可买" in updated_card_text
            assert "$49.90" in updated_card_text

            sentinel_after = await _eval_ui(tab, "window.__l4_no_reload_sentinel")
            assert sentinel_after == "spa_alive_2026", "Full-page reload occurred instead of in-place SSE update!"

            # Audit Dark Theme @ 1440x900 on `/` and capture Screenshot 1
            await _ensure_theme(tab, "dark")
            await _audit_overflow_and_wcag_contrast(
                tab,
                expected_width=1440,
                theme_label="dark",
                route_label="/",
            )
            await _capture_png_screenshot(
                tab,
                screenshot_dir / "l4_dark_special_pids_1440x900.png",
            )

            # Audit Light Theme @ 1440x900 on `/`
            await _ensure_theme(tab, "light")
            await _audit_overflow_and_wcag_contrast(
                tab,
                expected_width=1440,
                theme_label="light",
                route_label="/",
            )
            await _ensure_theme(tab, "dark")

            # 5. Test Ctrl+K Command Palette
            await _eval_ui(
                tab,
                """window.dispatchEvent(new KeyboardEvent('keydown', {
                    key: 'k',
                    ctrlKey: true,
                    bubbles: true,
                    cancelable: true
                }))""",
            )
            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    "Boolean(document.querySelector('[role=\"dialog\"][aria-label=\"快捷命令与 PID 搜索面板\"]'))",
                ),
                description="Ctrl+K Command Palette dialog open",
            )
            assert await _set_react_input(
                tab,
                '[role="dialog"][aria-label="快捷命令与 PID 搜索面板"] input',
                "186",
            )
            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    "(document.querySelector('[role=\"dialog\"][aria-label=\"快捷命令与 PID 搜索面板\"]')?.textContent || '').includes('立即直连探测 PID #186')",
                ),
                description="Command Palette PID #186 quick action",
            )
            await _eval_ui(
                tab,
                "window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))",
            )
            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    "!document.querySelector('[role=\"dialog\"][aria-label=\"快捷命令与 PID 搜索面板\"]')",
                ),
                description="Command Palette closed via Escape",
            )

            # 6. Test Frontier Sniffer Drawer on `/`
            assert await _click_button_containing(tab, "未上新连号 PID 嗅探器")
            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    "Boolean(document.querySelector('#frontier-start-pid') && document.querySelector('#frontier-end-pid'))",
                ),
                description="Frontier Sniffer Drawer open",
            )
            assert await _set_react_input(tab, "#frontier-start-pid", "219")
            assert await _set_react_input(tab, "#frontier-end-pid", "220")
            assert await _click_button_containing(tab, "排队执行连号区间直连嗅探")
            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    "(document.body.textContent || '').includes('PID #219')",
                ),
                description="Frontier scan discovered PID #219",
            )
            await _eval_ui(
                tab,
                "window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))",
            )
            await _wait_until(
                lambda: _eval_ui(tab, "!document.querySelector('#frontier-start-pid')"),
                description="Frontier Drawer closed",
            )

            # 7. Test custom ConfirmDialog (verifying zero native window.confirm)
            assert await _click_button_containing(tab, "真实下单保护总开关")
            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    "Boolean(document.querySelector('[role=\"alertdialog\"]'))",
                ),
                description="ConfirmDialog alertdialog open",
            )
            dialog_title = await _eval_ui(
                tab,
                "document.querySelector('#confirm-dialog-title')?.textContent || ''",
            )
            assert "真实自动锁单总开关" in str(dialog_title)
            assert await _click_button_containing(
                tab,
                "取消",
                root_selector='[role="alertdialog"]',
            )
            await _wait_until(
                lambda: _eval_ui(tab, "!document.querySelector('[role=\"alertdialog\"]')"),
                description="ConfirmDialog dismissed",
            )

            # 7b. Test 1-click Pause / Resume Monitoring button & amber banner (Issue #1)
            assert await _click_button_containing(tab, "暂停监控")
            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    "(document.body.textContent || '').includes('全局自动监控已暂停') && (document.body.textContent || '').includes('监控已手动暂停')",
                ),
                description="Global monitoring paused amber banner & badge rendered",
            )
            paused_status_resp = await api_client.get(
                "/api/v1/scheduler/status",
                headers={"Authorization": f"Bearer {api_token}"},
            )
            assert paused_status_resp.status_code == 200
            assert paused_status_resp.json()["user_paused"] is True
            await _audit_overflow_and_wcag_contrast(
                tab,
                expected_width=1440,
                theme_label="dark",
                route_label="/ (paused)",
            )

            assert await _click_button_containing(tab, "立即恢复监控")
            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    "!(document.body.textContent || '').includes('全局自动监控已暂停')",
                ),
                description="Global monitoring resumed and amber banner cleared",
            )
            resumed_status_resp = await api_client.get(
                "/api/v1/scheduler/status",
                headers={"Authorization": f"Bearer {api_token}"},
            )
            assert resumed_status_resp.status_code == 200
            assert resumed_status_resp.json()["user_paused"] is False

            # 8. Navigate to `/rules` & verify Two-Column Live Simulation (< 200ms) + Light Theme Screenshot 2
            assert await _click_button_containing(tab, "性价比直抢规则")
            await _wait_until(
                lambda: _eval_ui(
                    tab,
                    """(() => {
                        const txt = document.body.textContent || '';
                        return txt.includes('高性价比直抢规则中心')
                            && txt.includes('双栏实时离线模拟预览')
                            && /评估耗时\\s*[\\d.]+\\s*ms/.test(txt)
                            && txt.includes('LAX.AN4.Pro.MALIBU');
                    })()""",
                ),
                description="/rules page + Two-Column Live Simulation result",
            )

            sim_info = await _eval_ui(
                tab,
                """(() => {
                    const txt = document.body.textContent || '';
                    const m = txt.match(/评估耗时\\s*([\\d.]+)\\s*ms\\s*·\\s*命中\\s*(\\d+)\\s*款/);
                    return m ? { elapsed_ms: Number(m[1]), matched_count: Number(m[2]) } : null;
                })()""",
            )
            assert isinstance(sim_info, dict), "Failed to read live simulation badge on /rules"
            assert sim_info["elapsed_ms"] < 200, (
                f"AC-08.1 violation: Live Simulation took {sim_info['elapsed_ms']}ms >= 200ms"
            )
            assert sim_info["matched_count"] >= 1

            # Audit Dark Theme @ 1440x900 on `/rules`, then switch to Light Theme @ 1440x900 & capture Screenshot 2
            await _audit_overflow_and_wcag_contrast(
                tab,
                expected_width=1440,
                theme_label="dark",
                route_label="/rules",
            )
            await _ensure_theme(tab, "light")
            await _audit_overflow_and_wcag_contrast(
                tab,
                expected_width=1440,
                theme_label="light",
                route_label="/rules",
            )
            # Scroll cleanly so the Rule Builder action controls and Two-Column Live Simulator are framed without top-edge clipping
            await _eval_ui(
                tab,
                """(() => {
                    const headings = Array.from(document.querySelectorAll('main h2'));
                    const simHeading = headings.find((h) => (h.textContent || '').includes('双栏实时离线模拟预览'));
                    if (simHeading) {
                        const rect = simHeading.getBoundingClientRect();
                        const targetTop = Math.max(0, window.scrollY + rect.top - 205);
                        window.scrollTo({ top: targetTop, behavior: 'instant' });
                    }
                    return true;
                })()""",
            )
            await asyncio.sleep(0.15)
            await _capture_png_screenshot(
                tab,
                screenshot_dir / "l4_light_rules_simulator_1440x900.png",
            )
            await _eval_ui(tab, "window.scrollTo({ top: 0, behavior: 'instant' })")

            # 9. Visit remaining routes `/orders`, `/events`, `/settings` at 1440x900
            for nav_label, expected_h1, route_path in (
                ("抢购队列与战报", "抢购队列与订单战报", "/orders"),
                ("动态流与通知审计", "实时动态流与通知投递审计", "/events"),
                ("浏览器与系统设置", "浏览器连接守护与系统设置", "/settings"),
            ):
                assert await _click_button_containing(tab, nav_label)
                await _wait_until(
                    lambda h1_txt=expected_h1, rp=route_path: _eval_ui(
                        tab,
                        f"window.location.pathname === {json.dumps(rp)} && (document.querySelector('main h1')?.textContent || '').includes({json.dumps(h1_txt)})",
                    ),
                    description=f"Route {route_path} ({expected_h1})",
                )
                await _audit_overflow_and_wcag_contrast(
                    tab,
                    expected_width=1440,
                    theme_label="light",
                    route_label=route_path,
                )

            # 10. Audit Mobile Responsive Viewport (`390x844`) across BOTH Light and Dark themes
            await _set_viewport(tab, 390, 844)
            for mobile_nav, route_path in (
                ("盯盘池", "/"),
                ("直抢规则", "/rules"),
                ("订单战报", "/orders"),
                ("实时动态", "/events"),
                ("系统设置", "/settings"),
            ):
                assert await _click_button_containing(
                    tab,
                    mobile_nav,
                    root_selector='nav[aria-label="移动端底部主导航"]',
                )
                await _wait_until(
                    lambda rp=route_path: _eval_ui(
                        tab,
                        f"window.location.pathname === {json.dumps(rp)} && Boolean(document.querySelector('main h1'))",
                    ),
                    description=f"Mobile route {route_path}",
                )
                await _ensure_theme(tab, "light")
                await _audit_overflow_and_wcag_contrast(
                    tab,
                    expected_width=390,
                    theme_label="light",
                    route_label=f"mobile:{route_path}",
                )
                await _ensure_theme(tab, "dark")
                await _audit_overflow_and_wcag_contrast(
                    tab,
                    expected_width=390,
                    theme_label="dark",
                    route_label=f"mobile:{route_path}",
                )

            # 11. Final assertions: 0 JS console/runtime errors & 0 external origin requests
            assert runtime_exceptions == [], f"JS runtime exceptions detected: {runtime_exceptions}"
            assert console_errors == [], f"Browser console errors detected: {console_errors}"
            assert external_requests == [], f"External CDN/origin leaks detected: {external_requests}"

    finally:
        # Close UI client browser FIRST so active EventSource('/api/v1/stream') disconnects cleanly
        await ui_browser.stop()
        uvi_server.should_exit = True
        if server_task is not None:
            try:
                await asyncio.wait_for(server_task, timeout=10.0)
            except TimeoutError:
                uvi_server.force_exit = True
                await asyncio.gather(server_task, return_exceptions=True)
        await whmcs.stop()

        assert find_processes_using_profile(ui_profile_dir) == []
        assert find_processes_using_profile(server_profile_dir) == []
