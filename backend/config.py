"""Application configuration & master key management (03-数据与接口.md §3.4)."""

from __future__ import annotations

import base64
from functools import lru_cache
import logging
import os
from pathlib import Path
import secrets
import sys
from typing import Literal

from cryptography.fernet import Fernet
from pydantic import AliasChoices, Field, PrivateAttr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

_DEFAULT_DATA_DIRS = {Path("data"), Path("./data")}


def normalize_fernet_key(raw_key: str | bytes) -> bytes:
    """Validate or normalize a 32-byte key into URL-safe base64 Fernet format."""
    if isinstance(raw_key, bytes):
        candidate = raw_key.strip()
        raw_str = candidate.decode("utf-8", errors="ignore")
    else:
        raw_str = raw_key.strip()
        candidate = raw_str.encode("utf-8")

    if not candidate:
        raise ValueError("Master key cannot be empty")

    # 1. Standard 44-byte URL-safe base64 Fernet key
    try:
        Fernet(candidate)
        return candidate
    except Exception:
        pass

    # 2. 64-character hex representation of 32 bytes
    if len(raw_str) == 64:
        try:
            decoded_hex = bytes.fromhex(raw_str)
            encoded = base64.urlsafe_b64encode(decoded_hex)
            Fernet(encoded)
            return encoded
        except ValueError:
            pass

    # 3. Raw 32-byte ASCII string
    if len(candidate) == 32:
        encoded = base64.urlsafe_b64encode(candidate)
        Fernet(encoded)
        return encoded

    raise ValueError(
        "APP_MASTER_KEY must be a URL-safe base64-encoded 32-byte Fernet key "
        "(or 64-char hex / 32-byte raw key)"
    )


def _write_key_file_secure(path: Path, key_bytes: bytes) -> None:
    """Atomically write master key file with 0600 permissions on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, key_bytes + b"\n")
    finally:
        os.close(fd)
    if not sys.platform.startswith("win"):
        os.chmod(path, 0o600)


class Settings(BaseSettings):
    """Pydantic settings implementing 03-数据与接口.md §3.4."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
    )

    # 基础运行与安全
    APP_HOST: str = "127.0.0.1"
    APP_PORT: int = Field(default=8090, ge=1, le=65535)
    LOG_LEVEL: str = "INFO"
    DATA_DIR: Path = Path("./data")
    SECRETS_DIR: Path | None = None
    MASTER_KEY_PATH: Path | None = None
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str = ""
    APP_MASTER_KEY: str = ""
    API_BEARER_TOKEN: str = Field(
        default="",
        validation_alias=AliasChoices("API_BEARER_TOKEN", "API_TOKEN"),
    )
    SESSION_TTL_SECONDS: int = Field(default=7 * 86400, ge=60)

    # DMIT 官方基地址（支持离线伪 WHMCS E2E 靶场覆盖为 http://127.0.0.1:<port>）
    DMIT_BASE_URL: str = "https://www.dmit.io"

    # nodriver 浏览器与跨平台显示层
    BROWSER_EXECUTABLE_PATH: str = ""
    BROWSER_USER_DATA_DIR: Path | None = None
    BROWSER_AUTO_START: bool = True
    SCHEDULER_AUTO_START: bool = True
    NOTIFICATION_HUB_AUTO_START: bool = True
    TELEGRAM_AUTO_START: bool = True
    LINUX_ENABLE_XVFB: bool = True
    LINUX_ENABLE_NOVNC: bool = True
    XVFB_DISPLAY: str = ":99"
    NOVNC_HOST: str = "127.0.0.1"
    NOVNC_PORT: int = Field(default=6080, ge=1, le=65535)
    DMIT_PROXY_URL: str = Field(
        default="",
        validation_alias=AliasChoices("DMIT_PROXY_URL", "DMIT_PROXY"),
    )

    # 分级探测调度与前向嗅探（四级错峰防稀释 + 防 WAF 拟人低频节流）
    SCHEDULER_PAUSED: bool = False
    SNIPE_POLL_SECONDS: int = Field(default=60, ge=15)
    WATCHLIST_POLL_SECONDS: int = Field(default=1800, ge=15)
    SPECIAL_LOW_POLL_SECONDS: int = Field(default=1800, ge=15)
    ANNOUNCEMENT_POLL_SECONDS: int = Field(default=900, ge=30)
    CATALOG_POLL_SECONDS: int = Field(default=7200, ge=60)
    REGULAR_POLL_SECONDS: int = Field(default=7200, ge=60)
    ENABLE_FRONTIER_EXPLORER: bool = True
    FRONTIER_WINDOW_SIZE: int = Field(default=15, ge=1, le=200)

    # 自动结账与资金安全熔断
    ENABLE_LIVE_ORDERS: bool = False
    DEFAULT_PAYMENT_GATEWAY: str = "auto"
    AUTO_CLEAR_CART: bool = True
    GLOBAL_DAILY_ORDER_LIMIT: int = Field(default=1, ge=0)

    # 通知与交互渠道
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""
    TELEGRAM_THREAD_ID: str = ""
    TELEGRAM_ENABLE_COMMANDS: bool = True
    TELEGRAM_ALLOWED_IDS: str = ""
    BARK_URL: str = ""
    BARK_LEVEL: Literal["active", "timeSensitive", "passive", "critical"] | str = (
        "timeSensitive"
    )
    WEBHOOK_URL: str = ""
    WEBHOOK_FORMAT: str = "json"
    NTFY_TOKEN: str = ""
    INBOUND_WEBHOOK_TOKEN: str = ""

    _cached_master_key: bytes | None = PrivateAttr(default=None)
    _resolved_key_file: Path | None = PrivateAttr(default=None)
    _generated_admin_password: bool = PrivateAttr(default=False)

    @model_validator(mode="after")
    def _finalize_settings(self) -> Settings:
        self.DMIT_BASE_URL = self.DMIT_BASE_URL.rstrip("/")
        if self.BROWSER_USER_DATA_DIR is None:
            self.BROWSER_USER_DATA_DIR = Path(self.DATA_DIR) / "chrome-profile"
        if not self.ADMIN_PASSWORD:
            self.ADMIN_PASSWORD = secrets.token_urlsafe(16)
            self._generated_admin_password = True
        if self.APP_MASTER_KEY.strip():
            self._cached_master_key = normalize_fernet_key(self.APP_MASTER_KEY)
        return self

    @property
    def admin_password_was_generated(self) -> bool:
        return self._generated_admin_password

    @property
    def db_path(self) -> Path:
        return Path(self.DATA_DIR) / "sniper.db"

    @property
    def backups_dir(self) -> Path:
        return Path(self.DATA_DIR) / "backups"

    @property
    def browser_profile_dir(self) -> Path:
        assert self.BROWSER_USER_DATA_DIR is not None
        return Path(self.BROWSER_USER_DATA_DIR)

    @property
    def sqlite_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.db_path.resolve().as_posix()}"

    @property
    def sync_sqlite_url(self) -> str:
        return f"sqlite:///{self.db_path.resolve().as_posix()}"

    @property
    def telegram_allowed_id_set(self) -> set[int]:
        ids: set[int] = set()
        for part in self.TELEGRAM_ALLOWED_IDS.split(","):
            token = part.strip()
            if not token:
                continue
            try:
                ids.add(int(token))
            except ValueError:
                logger.warning("Ignoring invalid integer in TELEGRAM_ALLOWED_IDS: %r", token)
        return ids

    @property
    def resolved_master_key_path(self) -> Path | None:
        return self._resolved_key_file

    def _candidate_key_paths(self) -> list[Path]:
        if self.MASTER_KEY_PATH is not None:
            return [Path(self.MASTER_KEY_PATH)]
        if self.SECRETS_DIR is not None:
            return [Path(self.SECRETS_DIR) / "master.key", Path(self.DATA_DIR) / "master.key"]
        data_dir = Path(self.DATA_DIR)
        if data_dir in _DEFAULT_DATA_DIRS:
            return [Path("secrets") / "master.key", data_dir / "master.key"]
        return [data_dir / "master.key"]

    def ensure_master_key(self) -> bytes:
        """Resolve APP_MASTER_KEY or load/auto-generate 32-byte Fernet master key file."""
        if self._cached_master_key is not None:
            return self._cached_master_key

        if self.APP_MASTER_KEY.strip():
            self._cached_master_key = normalize_fernet_key(self.APP_MASTER_KEY)
            return self._cached_master_key

        candidates = self._candidate_key_paths()
        for path in candidates:
            if path.is_file():
                raw = path.read_text(encoding="utf-8").strip()
                if raw:
                    if not sys.platform.startswith("win"):
                        try:
                            os.chmod(path, 0o600)
                        except OSError:
                            pass
                    self._cached_master_key = normalize_fernet_key(raw)
                    self._resolved_key_file = path
                    return self._cached_master_key

        generated = Fernet.generate_key()
        last_err: OSError | None = None
        for path in candidates:
            try:
                _write_key_file_secure(path, generated)
                self._cached_master_key = generated
                self._resolved_key_file = path
                logger.info("Generated new Fernet master key at %s", path)
                return generated
            except OSError as exc:
                last_err = exc
                continue

        raise RuntimeError(f"Unable to persist master.key to {candidates}: {last_err}")

    @property
    def master_key(self) -> bytes:
        return self.ensure_master_key()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()


def __getattr__(name: str) -> object:
    if name == "settings":
        return get_settings()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
