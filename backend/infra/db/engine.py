"""SQLAlchemy 2.0 AsyncEngine + SQLite WAL setup & programmatic backup migrations."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from pathlib import Path
import sqlite3
import time
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from backend.config import Settings

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _apply_sqlite_wal_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
    """Configure SQLite WAL, synchronous, foreign_keys, and busy_timeout pragmas."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA busy_timeout=5000;")
    finally:
        cursor.close()


def _normalize_sqlite_async_url(url_or_path: str | Path) -> str:
    if isinstance(url_or_path, Path):
        url_or_path.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite+aiosqlite:///{url_or_path.resolve().as_posix()}"
    if "://" not in url_or_path:
        path = Path(url_or_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite+aiosqlite:///{path.resolve().as_posix()}"
    if url_or_path.startswith("sqlite:///"):
        raw_path = url_or_path.removeprefix("sqlite:///")
        if raw_path and raw_path != ":memory:":
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
        return "sqlite+aiosqlite:///" + raw_path
    if url_or_path.startswith("sqlite+aiosqlite:///"):
        raw_path = url_or_path.removeprefix("sqlite+aiosqlite:///")
        if raw_path and raw_path != ":memory:":
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
    return url_or_path


def create_db_engine(
    url_or_path: str | Path,
    *,
    echo: bool = False,
) -> AsyncEngine:
    """Create a SQLAlchemy 2.0 AsyncEngine with SQLite WAL pragmas enabled."""
    async_url = _normalize_sqlite_async_url(url_or_path)
    engine = create_async_engine(
        async_url,
        echo=echo,
        connect_args={"timeout": 5.0},
    )
    event.listen(engine.sync_engine, "connect", _apply_sqlite_wal_pragmas)
    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async_sessionmaker bound to the given AsyncEngine."""
    return async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


def build_alembic_config(db_path: Path) -> AlembicConfig:
    """Construct programmatic AlembicConfig pointing to the given SQLite DB file."""
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option(
        "sqlalchemy.url",
        f"sqlite:///{db_path.resolve().as_posix()}",
    )
    return cfg


def _inspect_existing_sqlite_state(db_path: Path) -> tuple[bool, str | None]:
    """Return (has_any_tables, current_alembic_revision) for an existing SQLite file."""
    if not db_path.is_file() or db_path.stat().st_size == 0:
        return False, None
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
        )
        tables = {row[0] for row in cur.fetchall()}
        if not tables:
            return False, None
        current_rev: str | None = None
        if "alembic_version" in tables:
            cur.execute("SELECT version_num FROM alembic_version LIMIT 1;")
            row = cur.fetchone()
            if row and isinstance(row[0], str):
                current_rev = row[0]
        return True, current_rev
    finally:
        conn.close()


def backup_sqlite_vacuum_into(
    db_path: Path,
    backups_dir: Path,
    revision_label: str,
    *,
    retain_count: int = 5,
) -> Path:
    """Create an online consistent SQLite backup using VACUUM INTO and prune > retain_count."""
    backups_dir.mkdir(parents=True, exist_ok=True)
    safe_rev = "".join(
        ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in revision_label
    )
    ts_sec = int(time.time())
    backup_path = backups_dir / f"sniper_pre_{safe_rev}_{ts_sec}.db"
    suffix = 1
    while backup_path.exists():
        backup_path = backups_dir / f"sniper_pre_{safe_rev}_{ts_sec}_{suffix}.db"
        suffix += 1

    escaped_dest = backup_path.resolve().as_posix().replace("'", "''")
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute(f"VACUUM INTO '{escaped_dest}';")
    finally:
        conn.close()

    prune_old_backups(backups_dir, retain_count=retain_count)
    logger.info("Created pre-migration SQLite snapshot at %s", backup_path)
    return backup_path


def prune_old_backups(backups_dir: Path, *, retain_count: int = 5) -> list[Path]:
    """Retain only the newest `retain_count` sniper_pre_*.db snapshots."""
    if not backups_dir.is_dir():
        return []
    snapshots = sorted(
        backups_dir.glob("sniper_pre_*.db"),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )
    removed: list[Path] = []
    for stale in snapshots[max(0, retain_count) :]:
        try:
            stale.unlink()
            removed.append(stale)
        except OSError:
            logger.warning("Failed to remove old backup snapshot: %s", stale)
    return removed


def run_migrations_sync(
    db_path: Path,
    *,
    backups_dir: Path | None = None,
    target_revision: str = "head",
    retain_backups: int = 5,
) -> Path | None:
    """Check pending Alembic revisions; VACUUM INTO backup if upgrading existing DB, then upgrade."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_backups_dir = (
        Path(backups_dir) if backups_dir is not None else (db_path.parent / "backups")
    )

    cfg = build_alembic_config(db_path)
    script = ScriptDirectory.from_config(cfg)
    if target_revision == "head":
        target_heads = script.get_heads()
        resolved_target = target_heads[0] if target_heads else "head"
    else:
        rev_obj = script.get_revision(target_revision)
        resolved_target = rev_obj.revision if rev_obj is not None else target_revision

    has_existing_tables, current_rev = _inspect_existing_sqlite_state(db_path)

    if has_existing_tables and current_rev == resolved_target:
        return None

    created_backup: Path | None = None
    if has_existing_tables and current_rev != resolved_target:
        created_backup = backup_sqlite_vacuum_into(
            db_path,
            resolved_backups_dir,
            resolved_target,
            retain_count=retain_backups,
        )

    command.upgrade(cfg, target_revision)
    return created_backup


async def run_startup_migrations(
    settings_or_db_path: Settings | Path,
    *,
    backups_dir: Path | None = None,
    target_revision: str = "head",
    retain_backups: int = 5,
) -> Path | None:
    """Async-safe startup migration runner with pre-upgrade VACUUM INTO backup."""
    if isinstance(settings_or_db_path, Settings):
        db_path = settings_or_db_path.db_path
        resolved_backups = backups_dir or settings_or_db_path.backups_dir
    else:
        db_path = Path(settings_or_db_path)
        resolved_backups = backups_dir or (db_path.parent / "backups")

    return await asyncio.to_thread(
        run_migrations_sync,
        db_path,
        backups_dir=resolved_backups,
        target_revision=target_revision,
        retain_backups=retain_backups,
    )


class DatabaseManager:
    """Lifecycle wrapper around SQLAlchemy AsyncEngine and AsyncSession factory."""

    def __init__(self, settings: Settings, *, echo: bool = False) -> None:
        self.settings = settings
        self.engine: AsyncEngine = create_db_engine(settings.db_path, echo=echo)
        self.session_factory: async_sessionmaker[AsyncSession] = create_session_factory(
            self.engine
        )

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as sess:
            try:
                yield sess
                await sess.commit()
            except Exception:
                await sess.rollback()
                raise

    async def health_check(self) -> bool:
        try:
            async with self.engine.connect() as conn:
                val = await conn.scalar(text("SELECT 1"))
                return val == 1
        except Exception:
            logger.exception("Database health check failed")
            return False

    async def dispose(self) -> None:
        await self.engine.dispose()
