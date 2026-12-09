"""Shared offline test fixtures ensuring zero external network access."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
import pytest

from backend.config import Settings
from backend.core.security import SecretManager
from backend.infra.db import DatabaseManager, run_startup_migrations, seed_database


@pytest.fixture
def isolated_settings(tmp_path: Path) -> Settings:
    """Create an isolated Settings instance rooted in pytest tmp_path (100% offline)."""
    data_dir = tmp_path / "data"
    return Settings(
        DATA_DIR=data_dir,
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD="TestStrongPassword!2026",
        DMIT_BASE_URL="http://127.0.0.1:18080",
        BROWSER_AUTO_START=False,
        SNIPE_POLL_SECONDS=20,
        TELEGRAM_BOT_TOKEN="123456789:AAFakeTelegramBotSecretTokenValue999",
        BARK_URL="https://bark.local.test/SuperSecretBarkDeviceKey888/",
        WEBHOOK_URL="https://open.feishu.cn/open-apis/bot/v2/hook/secret-feishu-hook-777",
        NTFY_TOKEN="tk_secret_ntfy_token_666",
        DMIT_PROXY_URL="socks5://proxy_admin:ProxyPassSecret555@127.0.0.1:11080",
        INBOUND_WEBHOOK_TOKEN="inbound_trigger_secret_444",
    )


@pytest.fixture
async def seeded_db(isolated_settings: Settings) -> AsyncIterator[DatabaseManager]:
    """Run Alembic migrations + seed 11 special PIDs & settings on an isolated SQLite WAL DB."""
    isolated_settings.ensure_master_key()
    await run_startup_migrations(isolated_settings)
    db = DatabaseManager(isolated_settings)
    secret_mgr = SecretManager.from_settings(isolated_settings)
    async with db.session() as session:
        await seed_database(session, isolated_settings, secret_mgr)
    try:
        yield db
    finally:
        await db.dispose()
