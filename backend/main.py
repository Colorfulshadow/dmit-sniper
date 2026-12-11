"""Full-stack FastAPI application assembly, security/CSP headers, lifespan orchestration, and single-port React SPA host."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from backend import __version__
from backend.api import (
    auth,
    browser as browser_router,
    orders,
    products,
    rules,
    settings as settings_router,
    stream,
    triggers,
)
from backend.api.deps import ApiError, install_error_handlers
from backend.config import Settings, get_settings
from backend.core.events import AsyncEventBus
from backend.core.security import SecretManager
from backend.core.types import BrowserDriverAdapter, RawPageSnapshot
from backend.infra.browser import NodriverBrowserEngine
from backend.infra.db import (
    BrowserSessionRepository,
    DatabaseManager,
    SystemSettingsRepository,
    run_startup_migrations,
    seed_database,
)
from backend.infra.notify import NotificationHub
from backend.services.checkout import CheckoutOrchestrator
from backend.services.scheduler import TieredScheduler
from backend.services.session_guard import SessionGuard
from backend.services.telegram_bot import TelegramBotController

_LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_VALID_LOG_LEVELS: dict[str, int] = {
    "CRITICAL": logging.CRITICAL,
    "ERROR": logging.ERROR,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "INFO": logging.INFO,
    "DEBUG": logging.DEBUG,
}
_owns_root_logging = False


def configure_logging(level: str | int | None = None) -> int:
    """Initialize root and `backend.*` log levels so INFO diagnostics are emitted under Uvicorn."""
    global _owns_root_logging
    if isinstance(level, int):
        resolved_level = level
    else:
        raw_level = (
            str(level).strip()
            if level is not None and str(level).strip()
            else os.environ.get("LOG_LEVEL", "INFO").strip()
        ).upper()
        resolved_level = _VALID_LOG_LEVELS.get(raw_level, logging.INFO)

    root_logger = logging.getLogger()
    if not root_logger.handlers:
        logging.basicConfig(level=resolved_level, format=_LOG_FORMAT)
        _owns_root_logging = True
    elif _owns_root_logging:
        root_logger.setLevel(resolved_level)

    logging.getLogger("backend").setLevel(resolved_level)
    noisy_floor = max(resolved_level, logging.WARNING)
    logging.getLogger("httpx").setLevel(noisy_floor)
    logging.getLogger("httpcore").setLevel(noisy_floor)
    return resolved_level


configure_logging()
logger = logging.getLogger(__name__)

DEFAULT_FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"

CSP_HEADER_VALUE = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self' ws: wss:; "
    "frame-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'self'"
)


def create_app(
    settings: Settings | None = None,
    *,
    browser_engine: BrowserDriverAdapter | None = None,
    frontend_dist_dir: Path | None = None,
) -> FastAPI:
    """Assemble full-stack FastAPI app wiring M1 DB/Browser + M2 Scheduler/Guard + M3 Checkout/Notify/TG + M4 SPA."""
    configure_logging(settings.LOG_LEVEL if settings is not None else None)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg = settings or get_settings()
        configure_logging(cfg.LOG_LEVEL)
        cfg.ensure_master_key()
        if cfg.admin_password_was_generated:
            logger.warning(
                "ADMIN_PASSWORD was not set; generated initial password for '%s': %s",
                cfg.ADMIN_USERNAME,
                cfg.ADMIN_PASSWORD,
            )

        await run_startup_migrations(cfg)

        db = DatabaseManager(cfg)
        secret_manager = SecretManager.from_settings(cfg)
        event_bus = AsyncEventBus()

        effective_proxy = cfg.DMIT_PROXY_URL
        use_extended_catalog = cfg.DMIT_BASE_URL.lower().startswith("https://")
        async with db.session() as session:
            await seed_database(
                session,
                cfg,
                secret_manager,
                include_extended_catalog=use_extended_catalog,
            )
            settings_repo = SystemSettingsRepository(session, secret_manager)
            stored_proxy = await settings_repo.get_value("DMIT_PROXY_URL", "")
            if stored_proxy:
                effective_proxy = stored_proxy

        engine_instance: BrowserDriverAdapter = browser_engine or NodriverBrowserEngine(
            cfg,
            proxy_url=effective_proxy,
        )

        notification_hub = NotificationHub(
            db=db,
            secret_manager=secret_manager,
            event_bus=event_bus,
        )
        session_guard = SessionGuard(
            db=db,
            browser=engine_instance,
            event_bus=event_bus,
            settings=cfg,
        )

        async def _on_checkout_gate(snap: RawPageSnapshot, reason: str) -> None:
            await session_guard.trip_gate(
                status="challenge_gated",
                gate_reason=reason,
                cf_ray=snap.cf_ray,
                url=snap.requested_url,
            )

        checkout = CheckoutOrchestrator(
            db=db,
            browser=engine_instance,
            settings=cfg,
            secret_manager=secret_manager,
            event_bus=event_bus,
            on_gate_detected=_on_checkout_gate,
        )
        scheduler = TieredScheduler(
            db=db,
            browser=engine_instance,
            event_bus=event_bus,
            session_guard=session_guard,
            settings=cfg,
            snipe_dispatcher=checkout.enqueue_snipe,
        )
        telegram_bot = TelegramBotController(
            db=db,
            settings=cfg,
            secret_manager=secret_manager,
            browser=engine_instance,
            checkout=checkout,
            probe_callback=lambda pid: scheduler.probe_single_pid(
                pid,
                priority=1,
                discovery_source="manual",
                evaluate_rules=False,
            ),
            pause_scheduler_callback=lambda paused: scheduler.set_user_paused(
                paused,
                persist=True,
                emit_event=True,
                source="telegram",
            ),
            event_bus=event_bus,
        )

        app.state.settings = cfg
        app.state.db = db
        app.state.secret_manager = secret_manager
        app.state.event_bus = event_bus
        app.state.browser = engine_instance
        app.state.notification_hub = notification_hub
        app.state.notify_hub = notification_hub
        app.state.session_guard = session_guard
        app.state.checkout = checkout
        app.state.scheduler = scheduler
        app.state.telegram_bot = telegram_bot

        if cfg.NOTIFICATION_HUB_AUTO_START:
            await notification_hub.start()

        # Recover interrupted verifying/submitting orders -> needs_review + emit critical alert (AC-10.2)
        recovered = await checkout.recover_interrupted_on_startup()
        if recovered:
            logger.warning(
                "Recovered %d interrupted order(s) to needs_review on startup",
                len(recovered),
            )

        if cfg.BROWSER_AUTO_START:
            try:
                await engine_instance.start()
                async with db.session() as session:
                    b_repo = BrowserSessionRepository(session)
                    b_state = await b_repo.get_state()
                    if b_state.health_status == "unconfigured":
                        await b_repo.update_state(health_status="healthy")
            except Exception as exc:
                logger.exception("Browser engine failed to start during lifespan: %s", exc)
                async with db.session() as session:
                    b_repo = BrowserSessionRepository(session)
                    await b_repo.update_state(
                        health_status="unconfigured",
                        last_error_message=str(exc)[:500],
                    )

        await scheduler.sync_pause_from_db()
        if cfg.SCHEDULER_AUTO_START:
            await session_guard.start()
            await scheduler.start()

        if cfg.TELEGRAM_AUTO_START:
            await telegram_bot.start()

        try:
            yield
        finally:
            for svc_name, stop_coro in (
                ("telegram_bot", telegram_bot.stop),
                ("scheduler", scheduler.stop),
                ("session_guard", session_guard.stop),
                ("notification_hub", notification_hub.stop),
                ("browser_engine", engine_instance.stop),
                ("database", db.dispose),
            ):
                try:
                    await stop_coro()
                except Exception:
                    logger.exception("Error stopping %s during shutdown", svc_name)

    application = FastAPI(
        title="DMIT Special PID Monitor & Sniper",
        version=__version__,
        lifespan=lifespan,
    )
    install_error_handlers(application)

    @application.middleware("http")
    async def security_headers_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        # Apply strict offline-safe CSP to HTML & UI responses (do not restrict internal noVNC inline scripts if needed)
        if not request.url.path.startswith("/api/v1/browser/novnc"):
            resp.headers.setdefault("Content-Security-Policy", CSP_HEADER_VALUE)
        return resp

    @application.get("/health", tags=["system"])
    async def health_check(request: Request) -> dict[str, Any]:
        db: DatabaseManager = request.app.state.db
        browser: Any = request.app.state.browser

        db_ok = await db.health_check()
        browser_status = "unconfigured"
        browser_running = bool(getattr(browser, "is_running", False))

        if db_ok:
            try:
                async with db.session() as session:
                    b_state = await BrowserSessionRepository(session).get_state()
                    persisted_status = b_state.health_status
                if persisted_status in {
                    "cooldown_retrying",
                    "challenge_gated",
                    "login_expired",
                    "proxy_error",
                }:
                    browser_status = persisted_status
                elif browser_running:
                    browser_status = "healthy"
                else:
                    browser_status = persisted_status
            except Exception:
                browser_status = "healthy" if browser_running else "error"

        return {
            "ok": bool(db_ok),
            "db": "ok" if db_ok else "error",
            "browser": browser_status,
        }

    # Register all API, SSE, RSS, noVNC, and Webhook Trigger routers
    application.include_router(auth.router)
    application.include_router(stream.router)
    application.include_router(products.router)
    application.include_router(rules.router)
    application.include_router(browser_router.router)
    application.include_router(orders.router)
    application.include_router(settings_router.router)
    application.include_router(triggers.router)

    # Single-port React SPA hosting (DEC-05)
    dist_dir = (frontend_dist_dir or DEFAULT_FRONTEND_DIST).resolve()
    index_file = dist_dir / "index.html"
    assets_dir = dist_dir / "assets"

    if assets_dir.is_dir():
        application.mount(
            "/assets",
            StaticFiles(directory=str(assets_dir)),
            name="frontend-assets",
        )

    @application.get("/{full_path:path}", include_in_schema=False)
    async def spa_or_api_fallback(full_path: str) -> Response:
        normalized = full_path.strip("/")
        if normalized == "api" or normalized.startswith("api/"):
            raise ApiError(
                status_code=404,
                code="NOT_FOUND",
                message=f"未找到 API 路由: /{normalized}",
            )

        if index_file.is_file():
            if normalized:
                candidate = (dist_dir / normalized).resolve()
                if (
                    candidate.is_relative_to(dist_dir)
                    and candidate.is_file()
                ):
                    return FileResponse(candidate)
            return FileResponse(index_file)

        raise ApiError(
            status_code=404,
            code="FRONTEND_NOT_BUILT",
            message="前端静态包 (frontend/dist/index.html) 尚未构建",
        )

    return application


app = create_app()
