"""Regression tests for application logging initialization and Chromium CDP hang auto-recovery."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import nodriver as uc
import pytest

from backend.config import Settings
from backend.core.events import AsyncEventBus
from backend.core.types import RawPageSnapshot
from backend.infra.browser import nodriver_engine
from backend.infra.browser.nodriver_engine import NodriverBrowserEngine
from backend.infra.db import DatabaseManager, run_startup_migrations
from backend.main import configure_logging
from backend.services.session_guard import SessionGuard


def test_configure_logging_enables_backend_info_and_silences_httpx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    level = configure_logging()
    assert level == logging.INFO
    assert logging.getLogger("backend").level == logging.INFO
    assert logging.getLogger("backend.services.session_guard").isEnabledFor(logging.INFO)
    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING

    debug_level = configure_logging("DEBUG")
    assert debug_level == logging.DEBUG
    assert logging.getLogger("backend").level == logging.DEBUG
    configure_logging("INFO")


def test_is_running_detects_closed_cdp_websocket_even_when_pid_alive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nodriver_engine, "_is_pid_alive", lambda _pid: True)
    engine = NodriverBrowserEngine(user_data_dir=tmp_path)

    fake_conn = uc.Connection.__new__(uc.Connection)
    fake_conn._process = SimpleNamespace(returncode=None)
    fake_conn.socket = SimpleNamespace(close_code=None, state=SimpleNamespace(name="OPEN"))
    fake_conn._listener_task = None

    engine._browser = fake_conn  # type: ignore[assignment]
    engine._browser_pid = 12345
    assert engine.is_running is True

    # Simulate WebSocket closed while Chromium OS PID 12345 remains alive
    fake_conn.socket = SimpleNamespace(close_code=1006, state=SimpleNamespace(name="CLOSED"))
    assert engine.is_running is False


async def test_fetch_page_and_takeover_auto_restart_when_cdp_hangs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nodriver_engine, "_is_pid_alive", lambda _pid: True)
    engine = NodriverBrowserEngine(
        user_data_dir=tmp_path,
        dmit_base_url="https://www.dmit.io",
        cdp_command_timeout_s=0.2,
        cdp_ping_timeout_s=0.1,
    )

    hung_tab = Mock()
    hung_tab.target = SimpleNamespace(
        type_="page",
        url="https://www.dmit.io/clientarea.php",
        target_id="t-hung",
    )
    hung_tab.attach = AsyncMock()
    hung_tab.add_handler = Mock()
    hung_tab.remove_handler = Mock()

    async def _hung_tab_send(_cmd: object) -> object:
        method = next(_cmd)["method"]  # type: ignore[arg-type]
        if method in {"Page.enable", "Network.enable"}:
            return {}
        # Hang on Page.navigate and Page.stopLoading / Runtime.evaluate
        await asyncio.sleep(5.0)
        return {}

    hung_tab.send = _hung_tab_send

    hung_browser = Mock()
    hung_browser._process = SimpleNamespace(returncode=None, pid=1001)
    hung_browser.targets = [hung_tab]
    hung_browser.update_targets = AsyncMock()

    async def _hung_browser_send(_cmd: object) -> object:
        await asyncio.sleep(5.0)
        return {}

    hung_browser.send = _hung_browser_send
    hung_browser.aclose = AsyncMock()

    healthy_tab = Mock()
    healthy_tab.target = SimpleNamespace(
        type_="page",
        url="https://www.dmit.io/clientarea.php",
        target_id="t-healthy",
    )
    healthy_tab.attach = AsyncMock()
    healthy_tab.bring_to_front = AsyncMock()

    healthy_browser = Mock()
    healthy_browser._process = SimpleNamespace(returncode=None, pid=2002)
    healthy_browser.targets = [healthy_tab]
    healthy_browser.update_targets = AsyncMock()
    healthy_browser.send = AsyncMock(return_value={})
    healthy_browser.aclose = AsyncMock()

    engine._browser = hung_browser
    engine._browser_pid = 1001

    restarts: list[str] = []

    async def _fake_restart(*, reason: str = "") -> object:
        restarts.append(reason)
        engine._browser = healthy_browser
        engine._browser_pid = 2002
        engine._cdp_unhealthy = False
        engine._network_enabled_tabs.clear()
        return healthy_browser

    orig_nav = engine._navigate_and_capture

    async def _patched_nav(tab: object, url: str, *, timeout_s: float = 20.0) -> RawPageSnapshot:
        if tab is healthy_tab:
            return RawPageSnapshot(
                requested_url=url,
                final_url=url,
                http_status=200,
                title="Client Area",
                html="<html><body>Recovered</body></html>",
                elapsed_ms=12,
                cf_ray="",
            )
        return await orig_nav(tab, url, timeout_s=0.15)  # type: ignore[arg-type]

    monkeypatch.setattr(engine, "restart", _fake_restart)
    monkeypatch.setattr(engine, "_navigate_and_capture", _patched_nav)

    snap = await engine.fetch_page("https://www.dmit.io/clientarea.php", timeout_s=0.15)
    assert snap.http_status == 200
    assert "Recovered" in snap.html
    assert len(restarts) == 1
    assert "TimeoutError" in restarts[0]
    assert engine.browser_pid == 2002

    # Simulate takeover hitting a hung browser again -> recovers and returns without HTTP 500
    engine._browser = hung_browser
    engine._browser_pid = 1001
    monkeypatch.setattr(nodriver_engine, "_bring_windows_pid_to_foreground", lambda _pid: None)
    mode = await engine.open_visible_takeover("https://www.dmit.io/clientarea.php")
    assert mode in {"local_window", "novnc"}
    assert len(restarts) == 2
    assert engine.browser_pid == 2002


async def test_pipe_drainers_consume_subprocess_stdout_and_stderr(tmp_path: Path) -> None:
    engine = NodriverBrowserEngine(user_data_dir=tmp_path)
    stdout_reader = asyncio.StreamReader()
    stderr_reader = asyncio.StreamReader()
    stdout_reader.feed_data(b"x" * 131072)
    stderr_reader.feed_data(b"y" * 131072)
    stdout_reader.feed_eof()
    stderr_reader.feed_eof()

    fake_subproc = SimpleNamespace(stdout=stdout_reader, stderr=stderr_reader)
    engine._start_pipe_drainers(fake_subproc)
    assert len(engine._pipe_drain_tasks) == 2
    await asyncio.gather(*engine._pipe_drain_tasks)
    assert stdout_reader.at_eof()
    assert stderr_reader.at_eof()
    await engine._stop_pipe_drainers()


async def test_session_guard_formats_empty_python313_timeout_error(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        DATA_DIR=tmp_path / "guard_timeout_data",
        ADMIN_PASSWORD="GuardTimeoutPassword!2026",
        DMIT_BASE_URL="http://127.0.0.1:18999",
    )
    cfg.ensure_master_key()
    await run_startup_migrations(cfg)
    db = DatabaseManager(cfg)
    try:
        failing_browser = Mock()
        failing_browser.is_running = True
        failing_browser.inspect_account = AsyncMock(side_effect=TimeoutError())
        failing_browser.fetch_page = AsyncMock(side_effect=TimeoutError())

        guard = SessionGuard(
            db=db,
            browser=failing_browser,
            event_bus=AsyncEventBus(),
            settings=cfg,
        )
        with caplog.at_level(logging.WARNING, logger="backend.services.session_guard"):
            dto = await guard.verify_and_recover(auto_probe=True)

        assert dto["health_status"] == "proxy_error"
        assert "TimeoutError" in (dto["last_error_message"] or "")
        assert any(
            "inspect_account failed, falling back / marking error: TimeoutError" in rec.getMessage()
            for rec in caplog.records
        )
    finally:
        await db.dispose()
