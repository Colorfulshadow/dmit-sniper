"""Real offline E2E tests for NodriverBrowserEngine against a 127.0.0.1 fixture HTTP server (SPK-01, SPK-02, SPK-04)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from backend.config import Settings
from backend.infra.browser import (
    CheckoutPageContext,
    NodriverBrowserEngine,
    find_processes_using_profile,
)
from backend.main import create_app


class _LocalWhmcsFixtureServer:
    """100% offline 127.0.0.1 async HTTP server simulating fingerprint, cookies, slow pages, and WHMCS DOM."""

    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self.port: int = 0
        self.request_log: list[str] = []

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            abort_clients = getattr(self._server, "abort_clients", None)
            if callable(abort_clients):
                abort_clients()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=1.0)
            except TimeoutError:
                pass

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_hdr = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            lines = raw_hdr[:-4].decode("latin-1").split("\r\n")
            _method, raw_target, _ver = lines[0].split(" ")
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            parsed = urlsplit(raw_target)
            path = parsed.path
            qs = parse_qs(parsed.query)
            self.request_log.append(raw_target)

            status = "200 OK"
            extra_headers: list[str] = []
            body_html = ""

            if path == "/fingerprint":
                body_html = """<!doctype html>
<html>
<head><title>Fingerprint Probe</title></head>
<body>
  <div id="fp"></div>
  <script>
    const payload = {
      webdriver: navigator.webdriver,
      userAgent: navigator.userAgent,
      languages: navigator.languages || []
    };
    document.getElementById('fp').textContent = JSON.stringify(payload);
  </script>
</body>
</html>"""
            elif path == "/set-session":
                extra_headers.append(
                    "Set-Cookie: dmit_persist_cookie=malibu_186_alive; Max-Age=7200; Path=/; SameSite=Lax"
                )
                body_html = """<!doctype html>
<html><head><title>Set Session</title></head>
<body>
  <script>localStorage.setItem('dmit_ls_token', 'persisted_local_storage_ok');</script>
  <p id="status">cookie-and-ls-written</p>
</body></html>"""
            elif path == "/check-session":
                cookie_hdr = headers.get("cookie", "")
                body_html = f"""<!doctype html>
<html><head><title>Check Session</title></head>
<body>
  <div id="server-cookie">{cookie_hdr}</div>
  <div id="client-ls"></div>
  <script>
    document.getElementById('client-ls').textContent = localStorage.getItem('dmit_ls_token') || 'missing';
  </script>
</body></html>"""
            elif path == "/gated-sample":
                status = "403 Forbidden"
                extra_headers.append("CF-Ray: 8f1234567890abcd-LAX")
                body_html = """<!doctype html>
<html><head><title>Just a moment...</title></head>
<body><div id="cf-wrapper">Checking your browser</div></body></html>"""
            elif path == "/redirect-empty":
                status = "302 Found"
                extra_headers.append(f"Location: {self.base_url}/cart.php")
                body_html = ""
            elif path == "/slow":
                delay_ms = int((qs.get("ms") or ["200"])[0])
                tag = (qs.get("tag") or ["unknown"])[0]
                await asyncio.sleep(delay_ms / 1000.0)
                body_html = f"""<!doctype html>
<html><head><title>Slow {tag}</title></head>
<body><span id="tag">{tag}</span></body></html>"""
            elif path == "/fake-checkout":
                body_html = """<!doctype html>
<html><head><title>Fake WHMCS Checkout</title></head>
<body>
  <form id="frmCheckout" onsubmit="event.preventDefault(); document.getElementById('result').textContent = document.getElementById('cycle').value + ':' + document.getElementById('accepttos').checked;">
    <select id="cycle" name="billingcycle">
      <option value="quarterly">Quarterly</option>
      <option value="annually">Annually</option>
    </select>
    <input type="checkbox" id="accepttos" name="accepttos" />
    <button type="submit" id="btnCompleteOrder">Complete Order</button>
  </form>
  <div id="result">pending</div>
</body></html>"""
            elif path == "/clientarea.php":
                body_html = """<!doctype html>
<html><head><title>Client Area - DMIT</title></head>
<body>
  <a href="/logout.php">Logout</a>
  <input type="email" name="email" value="alice.sniper@example.com" />
  <div class="credit-box">Available Credit Balance: $68.50 USD</div>
</body></html>"""
            elif path == "/cart.php":
                if (qs.get("a") or [""])[0] == "view":
                    body_html = """<!doctype html>
<html><head><title>Shopping Cart</title></head>
<body>
  <div class="view-cart-items">
    <div class="item"><span class="item-title">LAX.AN4.Pro.MALIBU</span></div>
  </div>
</body></html>"""
                else:
                    body_html = """<!doctype html>
<html><head><title>Storefront</title></head><body><div id="store">Cart Root</div></body></html>"""
            else:
                status = "404 Not Found"
                body_html = "<html><body>Not Found</body></html>"

            body_bytes = body_html.encode("utf-8")
            resp_lines = [
                f"HTTP/1.1 {status}",
                "Content-Type: text/html; charset=utf-8",
                f"Content-Length: {len(body_bytes)}",
                "Connection: close",
                *extra_headers,
            ]
            writer.write(("\r\n".join(resp_lines) + "\r\n\r\n").encode("latin-1") + body_bytes)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()


class _SimpleLoopbackAuthProxy:
    """Offline 127.0.0.1 authenticated HTTP proxy for SPK-02 real nodriver proxy test."""

    def __init__(self, user: str, password: str) -> None:
        self.expected = "Basic " + base64.b64encode(
            f"{user}:{password}".encode("utf-8")
        ).decode("ascii")
        self._server: asyncio.Server | None = None
        self.port: int = 0
        self.proxied_count: int = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            abort_clients = getattr(self._server, "abort_clients", None)
            if callable(abort_clients):
                abort_clients()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=1.0)
            except TimeoutError:
                pass

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        up_writer: asyncio.StreamWriter | None = None
        try:
            hdr = await reader.readuntil(b"\r\n\r\n")
            lines = hdr[:-4].decode("latin-1").split("\r\n")
            authed = any(
                line.lower().startswith("proxy-authorization:")
                and line.split(":", 1)[1].strip() == self.expected
                for line in lines[1:]
            )
            if not authed:
                writer.write(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="spk02"\r\n'
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                return

            method, target, version = lines[0].split(" ")
            if method.upper() == "CONNECT":
                host, _, port_str = target.rpartition(":")
                if host not in {"127.0.0.1", "localhost"}:
                    writer.write(
                        b"HTTP/1.1 502 Offline Loopback Only\r\nConnection: close\r\n\r\n"
                    )
                    await writer.drain()
                    return
                self.proxied_count += 1
                up_reader, up_writer = await asyncio.open_connection(
                    host, int(port_str or "80")
                )
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()

                async def _pump(
                    s_r: asyncio.StreamReader, s_w: asyncio.StreamWriter
                ) -> None:
                    try:
                        while chunk := await s_r.read(16384):
                            s_w.write(chunk)
                            await s_w.drain()
                    except Exception:
                        pass

                await asyncio.gather(_pump(reader, up_writer), _pump(up_reader, writer))
                return

            parsed = urlsplit(target)
            if parsed.hostname not in {"127.0.0.1", "localhost"}:
                writer.write(
                    b"HTTP/1.1 502 Offline Loopback Only\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                return

            self.proxied_count += 1
            up_reader, up_writer = await asyncio.open_connection(
                parsed.hostname, parsed.port or 80
            )
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            out_lines = [
                f"{method} {path} {version}",
                "Connection: close",
                *[
                    h
                    for h in lines[1:]
                    if not h.lower().startswith(
                        ("proxy-authorization:", "proxy-connection:", "connection:")
                    )
                ],
            ]
            up_writer.write(("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1"))
            await up_writer.drain()
            while chunk := await up_reader.read(16384):
                writer.write(chunk)
                await writer.drain()
        finally:
            if up_writer is not None:
                up_writer.close()
            writer.close()


@pytest.fixture
async def local_whmcs() -> _LocalWhmcsFixtureServer:
    srv = _LocalWhmcsFixtureServer()
    await srv.start()
    try:
        yield srv
    finally:
        await srv.stop()


async def test_nodriver_fingerprint_cookie_persistence_stale_lock_and_clean_stop(
    tmp_path: Path,
    local_whmcs: _LocalWhmcsFixtureServer,
) -> None:
    profile_dir = tmp_path / "persistent-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    # 1. Plant stale SingletonLock / SingletonSocket / SingletonCookie pointing to a dead PID
    dead_pid = 99_999_991
    lock_file = profile_dir / "SingletonLock"
    try:
        os.symlink(f"workstation-{dead_pid}", str(lock_file))
    except (OSError, NotImplementedError):
        lock_file.write_text(f"workstation-{dead_pid}", encoding="utf-8")
    (profile_dir / "SingletonSocket").write_text("stale", encoding="utf-8")
    (profile_dir / "SingletonCookie").write_text("stale", encoding="utf-8")

    engine1 = NodriverBrowserEngine(
        user_data_dir=profile_dir,
        dmit_base_url=local_whmcs.base_url,
    )
    try:
        await engine1.start()
        assert engine1.is_running is True

        # Verify navigator.webdriver === false and no HeadlessChrome in User-Agent (AC-01.1)
        fp_snap = await engine1.fetch_page(f"{local_whmcs.base_url}/fingerprint")
        assert fp_snap.http_status == 200
        assert fp_snap.title == "Fingerprint Probe"
        from bs4 import BeautifulSoup

        fp_json = json.loads(BeautifulSoup(fp_snap.html, "lxml").select_one("#fp").text)
        assert fp_json["webdriver"] is False
        assert "HeadlessChrome" not in fp_json["userAgent"]

        # Verify HTTP 403 + CF-Ray header + 302 redirect final_url capture
        gated_snap = await engine1.fetch_page(f"{local_whmcs.base_url}/gated-sample")
        assert gated_snap.http_status == 403
        assert gated_snap.cf_ray == "8f1234567890abcd-LAX"

        redir_snap = await engine1.fetch_page(f"{local_whmcs.base_url}/redirect-empty")
        assert redir_snap.final_url.endswith("/cart.php")

        # Verify inspect_account() against offline fake WHMCS
        acct = await engine1.inspect_account()
        assert acct["health_status"] == "healthy"
        assert acct["logged_in"] is True
        assert acct["masked_email"] == "al***@example.com"
        assert acct["credit_balance_usd"] == "68.50"
        assert acct["cart_item_count"] == 1

        # Set persistent cookie & localStorage before stopping
        set_snap = await engine1.fetch_page(f"{local_whmcs.base_url}/set-session")
        assert "cookie-and-ls-written" in set_snap.html
    finally:
        t0 = time.perf_counter()
        await engine1.stop()
        stop_elapsed = time.perf_counter() - t0

    # Verify stop() finished within 3s and left ZERO orphan browser processes (SPK-04)
    assert stop_elapsed < 3.0
    assert engine1.is_running is False
    assert find_processes_using_profile(profile_dir) == []

    # 2. Restart a second engine instance on the SAME user_data_dir and verify Cookie + LocalStorage persisted (AC-01.2)
    engine2 = NodriverBrowserEngine(
        user_data_dir=profile_dir,
        dmit_base_url=local_whmcs.base_url,
    )
    try:
        check_snap = await engine2.fetch_page(f"{local_whmcs.base_url}/check-session")
        assert "dmit_persist_cookie=malibu_186_alive" in check_snap.html
        assert "persisted_local_storage_ok" in check_snap.html
    finally:
        await engine2.stop()

    assert find_processes_using_profile(profile_dir) == []


async def test_nodriver_priority_0_checkout_preempts_priority_10_probes(
    tmp_path: Path,
    local_whmcs: _LocalWhmcsFixtureServer,
) -> None:
    profile_dir = tmp_path / "preempt-profile"
    engine = NodriverBrowserEngine(
        user_data_dir=profile_dir,
        dmit_base_url=local_whmcs.base_url,
    )
    completion_order: list[str] = []

    async def _probe_task(tag: str, priority: int, delay_ms: int) -> None:
        snap = await engine.fetch_page(
            f"{local_whmcs.base_url}/slow?tag={tag}&ms={delay_ms}",
            priority=priority,
        )
        assert f">{tag}<" in snap.html
        completion_order.append(tag)

    async def _checkout_flow(ctx: CheckoutPageContext) -> dict[str, str]:
        await ctx.goto(f"{local_whmcs.base_url}/fake-checkout")
        await ctx.set_value("#cycle", "annually")
        await ctx.set_checked("#accepttos", True)
        await ctx.click("#btnCompleteOrder")
        after = await ctx.get_snapshot()
        completion_order.append("checkout_p0")
        return {"html": after.html}

    try:
        await engine.start()

        # Start first low-priority task so it holds the active browser slot for ~450ms
        first_task = asyncio.create_task(_probe_task("p10_inflight", 10, 450))
        await asyncio.sleep(0.08)

        # Queue multiple priority=10 and priority=20 probes while browser is busy
        q1 = asyncio.create_task(_probe_task("p10_queued_1", 10, 40))
        q2 = asyncio.create_task(_probe_task("p20_queued_2", 20, 40))
        await asyncio.sleep(0.03)

        # Enqueue priority=0 exclusive checkout AFTER p10_queued_1 & p20_queued_2
        checkout_task = asyncio.create_task(
            engine.run_exclusive_checkout(_checkout_flow)
        )

        checkout_res, *_ = await asyncio.gather(checkout_task, first_task, q1, q2)
        assert "annually:true" in checkout_res["html"]

        # p10_inflight finishes -> checkout_p0 MUST preempt both queued probes!
        assert completion_order[0] == "p10_inflight"
        assert completion_order[1] == "checkout_p0"
        assert completion_order[2:] == ["p10_queued_1", "p20_queued_2"]
    finally:
        await engine.stop()

    assert find_processes_using_profile(profile_dir) == []


async def test_nodriver_with_authenticated_proxy_bridge_and_fastapi_health(
    tmp_path: Path,
    local_whmcs: _LocalWhmcsFixtureServer,
) -> None:
    upstream_proxy = _SimpleLoopbackAuthProxy("chrome_u", "chrome_secret_pw")
    await upstream_proxy.start()

    data_dir = tmp_path / "app_data"
    settings = Settings(
        DATA_DIR=data_dir,
        ADMIN_PASSWORD="StrongOfflinePassword123!",
        DMIT_BASE_URL=local_whmcs.base_url,
        DMIT_PROXY_URL=f"http://chrome_u:chrome_secret_pw@127.0.0.1:{upstream_proxy.port}",
        BROWSER_AUTO_START=True,
    )
    engine = NodriverBrowserEngine(
        settings,
        proxy_bypass_loopback=False,
    )
    fastapi_app = create_app(settings, browser_engine=engine)

    try:
        async with fastapi_app.router.lifespan_context(fastapi_app):
            transport = httpx.ASGITransport(app=fastapi_app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
            ) as client:
                health = await client.get("/health")
                assert health.status_code == 200
                assert health.json() == {
                    "ok": True,
                    "db": "ok",
                    "browser": "healthy",
                }

            snap = await engine.fetch_page(f"{local_whmcs.base_url}/fingerprint")
            assert snap.http_status == 200
            assert upstream_proxy.proxied_count >= 1
    finally:
        await engine.stop()
        await upstream_proxy.stop()

    assert find_processes_using_profile(settings.browser_profile_dir) == []
