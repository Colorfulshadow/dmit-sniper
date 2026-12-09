"""M1 Foundation unit & offline integration tests (config, security, events, SQLite WAL, Alembic VACUUM INTO, seeds, proxy bridge)."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import sqlite3
import struct
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
import httpx
from pydantic import ValidationError
import pytest
from sqlalchemy import text

from backend.config import Settings
from backend.core.events import SSE_EVENT_TYPES, AsyncEventBus
from backend.core.security import (
    SECRET_MASK,
    SESSION_COOKIE_NAME,
    SecretManager,
    create_session_cookie,
    decrypt_secret,
    encrypt_secret,
    hash_password,
    mask_email,
    mask_secret,
    session_cookie_options,
    verify_bearer_token,
    verify_constant_time_token,
    verify_password,
    verify_session_cookie,
    verify_trigger_token,
)
from backend.infra.browser.proxy_bridge import LocalProxyBridge
from backend.infra.browser.xvfb import XvfbSupervisor
from backend.infra.db import (
    BrowserSessionRepository,
    DatabaseManager,
    DuplicateActiveOrderError,
    EventRepository,
    FrontierStateRepository,
    NotificationDeliveryRepository,
    OptimisticLockError,
    OrderRepository,
    PidWatchRuleRepository,
    ProductRepository,
    SystemSettingsRepository,
    ValueSnipeRuleRepository,
    backup_sqlite_vacuum_into,
    run_startup_migrations,
    seed_database,
)


def test_settings_enforces_snipe_poll_minimum_and_master_key_generation(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValidationError):
        Settings(DATA_DIR=tmp_path / "bad", SNIPE_POLL_SECONDS=14)

    cfg = Settings(
        DATA_DIR=tmp_path / "good",
        SNIPE_POLL_SECONDS=15,
        DMIT_BASE_URL="http://127.0.0.1:19999/",
        TELEGRAM_ALLOWED_IDS="10001, 20002 ,invalid,30003",
    )
    assert cfg.SNIPE_POLL_SECONDS == 15
    assert cfg.DMIT_BASE_URL == "http://127.0.0.1:19999"
    assert cfg.telegram_allowed_id_set == {10001, 20002, 30003}

    # Auto-generates 32-byte Fernet master key on disk when APP_MASTER_KEY is unset
    key1 = cfg.ensure_master_key()
    key_file = tmp_path / "good" / "master.key"
    assert key_file.is_file()
    raw_decoded = base64.urlsafe_b64decode(key1)
    assert len(raw_decoded) == 32

    # Reloading Settings against the same DATA_DIR reuses the persisted master key
    cfg_reloaded = Settings(DATA_DIR=tmp_path / "good")
    assert cfg_reloaded.ensure_master_key() == key1

    # Explicit secrets/master.key path also works cleanly
    secrets_dir = tmp_path / "secrets"
    cfg_secrets = Settings(DATA_DIR=tmp_path / "d2", SECRETS_DIR=secrets_dir)
    key2 = cfg_secrets.ensure_master_key()
    assert (secrets_dir / "master.key").is_file()
    assert len(base64.urlsafe_b64decode(key2)) == 32


def test_security_fernet_argon2_scrypt_cookies_and_tokens() -> None:
    master_key = Fernet.generate_key()

    # Fernet round-trip & masking
    secret_val = "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
    ciphertext = encrypt_secret(secret_val, master_key)
    assert ciphertext != secret_val
    assert ciphertext.startswith("gAAAAA")
    assert decrypt_secret(ciphertext, master_key) == secret_val
    assert mask_secret(secret_val) == SECRET_MASK
    assert mask_secret("") == ""
    assert mask_email("alice@example.com") == "al***@example.com"

    with pytest.raises(ValueError):
        decrypt_secret(ciphertext, Fernet.generate_key())

    # Argon2id primary + scrypt fallback password hashing
    argon_hash = hash_password("MyAdminPass#2026")
    assert argon_hash.startswith("$argon2id$")
    assert verify_password("MyAdminPass#2026", argon_hash) is True
    assert verify_password("WrongPass", argon_hash) is False

    scrypt_hash = hash_password("MyScryptPass#2026", force_scrypt=True)
    assert scrypt_hash.startswith("scrypt$")
    assert verify_password("MyScryptPass#2026", scrypt_hash) is True
    assert verify_password("WrongPass", scrypt_hash) is False

    # HMAC-signed dmit_session HttpOnly cookie
    opts = session_cookie_options(ttl_seconds=3600)
    assert opts["key"] == SESSION_COOKIE_NAME
    assert opts["httponly"] is True

    cookie = create_session_cookie("admin", master_key, ttl_seconds=3600, now=1_700_000_000)
    verified = verify_session_cookie(cookie, master_key, now=1_700_001_000)
    assert verified is not None
    assert verified["username"] == "admin"

    # Expired, tampered, and wrong-key cookies must fail
    assert verify_session_cookie(cookie, master_key, now=1_700_003_601) is None
    assert verify_session_cookie(cookie + "x", master_key, now=1_700_000_100) is None
    assert verify_session_cookie(cookie, Fernet.generate_key(), now=1_700_000_100) is None

    # Constant-time Bearer & X-Trigger-Token verification
    assert verify_constant_time_token("", "") is False
    assert verify_constant_time_token(None, "secret") is False
    assert verify_bearer_token("Bearer api_tok_123", "api_tok_123") is True
    assert verify_bearer_token("Bearer wrong_tok", "api_tok_123") is False
    assert verify_trigger_token("trig_999", "trig_999") is True
    assert verify_trigger_token("trig_bad", "trig_999") is False


async def test_async_event_bus_fanout_and_sse_formatting() -> None:
    bus = AsyncEventBus(max_queue_size=4)
    listener_events: list[str] = []
    bus.on("*", lambda evt: listener_events.append(evt.event))

    async with bus.subscribe() as q_all, bus.subscribe({"order.updated"}) as q_orders:
        assert bus.subscriber_count == 2
        for etype in SSE_EVENT_TYPES:
            await bus.publish(etype, {"sample": etype})

        # q_orders filtered strictly to order.updated
        assert q_orders.qsize() == 1
        order_evt = await q_orders.get()
        assert order_evt.event == "order.updated"
        wire = order_evt.format_sse()
        assert "event: order.updated\n" in wire
        assert '"sample":"order.updated"' in wire

        # q_all bounded to max_queue_size=4 without blocking publisher (kept newest 4)
        assert q_all.qsize() == 4
        kept = [q_all.get_nowait().event for _ in range(4)]
        assert kept == list(SSE_EVENT_TYPES[-4:])

    assert bus.subscriber_count == 0
    assert listener_events == list(SSE_EVENT_TYPES)


async def test_sqlite_wal_pragmas_seeds_and_raw_fernet_ciphertext_on_disk(
    isolated_settings: Settings,
    seeded_db: DatabaseManager,
) -> None:
    # 1. Verify SQLite WAL & foreign_keys pragmas
    async with seeded_db.engine.connect() as conn:
        journal_mode = (await conn.scalar(text("PRAGMA journal_mode;"))).lower()
        foreign_keys = await conn.scalar(text("PRAGMA foreign_keys;"))
        busy_timeout = await conn.scalar(text("PRAGMA busy_timeout;"))
        tables = set(
            (
                await conn.scalars(
                    text(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
                    )
                )
            ).all()
        )
    assert journal_mode == "wal"
    assert foreign_keys == 1
    assert busy_timeout == 5000
    assert {
        "products",
        "pid_watch_rules",
        "value_snipe_rules",
        "orders",
        "events",
        "notification_deliveries",
        "pid_frontier_state",
        "browser_session_state",
        "system_settings",
        "alembic_version",
    }.issubset(tables)

    # 2. Verify 11 classic special PIDs seeded idempotently + control tables
    secret_mgr = SecretManager.from_settings(isolated_settings)
    async with seeded_db.session() as session:
        # Second call must be a no-op (idempotent)
        second_seed = await seed_database(session, isolated_settings, secret_mgr)
        assert second_seed["inserted_seed_pids"] == []

        prod_repo = ProductRepository(session)
        special_products = await prod_repo.list_products(is_special=True)
        seeded_pids = {p.pid for p in special_products}
        assert seeded_pids == {186, 183, 188, 189, 152, 182, 199, 204, 212, 215, 218}

        malibu = await prod_repo.get_by_pid(186)
        assert malibu is not None
        assert malibu.name == "LAX.AN4.Pro.MALIBU"
        assert malibu.region_code == "LAX"
        assert malibu.line_tier == "pro"
        assert malibu.discovery_source == "seed"
        assert malibu.value_score >= 90
        assert malibu.value_grade == "S"

        frontier = await FrontierStateRepository(session).get_state()
        assert frontier.max_known_valid_pid == 218
        assert frontier.frontier_window_size == 15

        browser_state = await BrowserSessionRepository(session).get_state()
        assert browser_state.id == 1
        assert browser_state.health_status == "unconfigured"

        # 3. Verify grouped public settings mask all secrets while internal get_value decrypts
        settings_repo = SystemSettingsRepository(session, secret_mgr)
        assert (
            await settings_repo.get_value("TELEGRAM_BOT_TOKEN")
            == isolated_settings.TELEGRAM_BOT_TOKEN
        )
        assert (
            await settings_repo.get_value("DMIT_PROXY_URL")
            == isolated_settings.DMIT_PROXY_URL
        )

        grouped = await settings_repo.get_grouped_settings()
        serialized_public = str(grouped)
        plaintext_secrets = [
            isolated_settings.ADMIN_PASSWORD,
            isolated_settings.TELEGRAM_BOT_TOKEN,
            isolated_settings.BARK_URL,
            isolated_settings.WEBHOOK_URL,
            isolated_settings.NTFY_TOKEN,
            isolated_settings.DMIT_PROXY_URL,
            isolated_settings.INBOUND_WEBHOOK_TOKEN,
        ]
        for secret in plaintext_secrets:
            assert secret not in serialized_public

        notif_items = {item["key"]: item for item in grouped["notifications"]}
        assert notif_items["TELEGRAM_BOT_TOKEN"]["is_configured"] is True
        assert notif_items["TELEGRAM_BOT_TOKEN"]["value"] == SECRET_MASK

        # Patching with mask placeholder preserves ciphertext untouched
        await settings_repo.patch_settings(
            {"notifications": {"TELEGRAM_BOT_TOKEN": "已配置密文 ••••••••"}}
        )
        assert (
            await settings_repo.get_value("TELEGRAM_BOT_TOKEN")
            == isolated_settings.TELEGRAM_BOT_TOKEN
        )

    # 4. Inspect raw SQLite + WAL binary bytes on disk: ZERO plaintext secret bytes! (AC-14.1)
    db_file = isolated_settings.db_path
    wal_file = Path(str(db_file) + "-wal")
    raw_disk_bytes = db_file.read_bytes()
    if wal_file.exists():
        raw_disk_bytes += wal_file.read_bytes()

    for secret in plaintext_secrets:
        assert secret.encode("utf-8") not in raw_disk_bytes

    # Confirm raw table stores Fernet ciphertext starting with gAAAAA
    conn = sqlite3.connect(str(db_file))
    try:
        rows = conn.execute(
            "SELECT key, value_text, is_encrypted FROM system_settings WHERE is_encrypted = 1;"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) >= 6
    for _k, v_text, is_enc in rows:
        assert is_enc == 1
        assert v_text.startswith("gAAAAA")


async def test_repositories_active_order_guard_optimistic_lock_and_crash_recovery(
    seeded_db: DatabaseManager,
) -> None:
    async with seeded_db.session() as session:
        rule_repo = PidWatchRuleRepository(session)
        r1 = await rule_repo.upsert_rule(186, mode="auto_buy", max_order_usd="55.00")
        assert r1.version == 1

        with pytest.raises(OptimisticLockError):
            await rule_repo.update_rule(r1.id, expected_version=99, max_order_usd="60.00")

        v_repo = ValueSnipeRuleRepository(session)
        vr = await v_repo.create_rule(
            name="LAX GIA Preset",
            preset_code="lax_pro_god",
            action="auto_buy",
            regions=["LAX"],
            tiers=["pro"],
            min_value_score=85,
            max_annual_usd="55.00",
            max_order_usd="55.00",
            max_orders=1,
        )
        await v_repo.increment_matched_orders(vr.id)
        assert vr.status == "matched"

        order_repo = OrderRepository(session)
        o1 = await order_repo.create_order(
            idempotency_key="snipe-186-round-1",
            pid=186,
            trigger_source="pid_rule",
            trigger_rule_id=r1.id,
            mode="auto_buy",
            status="submitting",
            billing_cycle="annually",
            total_due_usd="49.90",
        )
        assert o1.id > 0

        # Duplicate active order for PID 186 MUST be rejected
        with pytest.raises(DuplicateActiveOrderError):
            await order_repo.create_order(
                idempotency_key="snipe-186-round-2",
                pid=186,
                trigger_source="pid_rule",
                mode="auto_buy",
                status="queued",
            )

        # Simulate crash recovery on startup: submitting -> needs_review (AC-10.2)
        recovered = await order_repo.recover_interrupted_orders()
        assert [o.id for o in recovered] == [o1.id]
        assert o1.status == "needs_review"
        assert await order_repo.count_recent_auto_orders() == 1

        # While in needs_review, PID 186 is still guarded against duplicate orders!
        with pytest.raises(DuplicateActiveOrderError):
            await order_repo.create_order(
                idempotency_key="snipe-186-round-3",
                pid=186,
                trigger_source="pid_rule",
                mode="auto_buy",
                status="queued",
            )

        # Once marked failed, a new order for PID 186 can be created
        await order_repo.update_order_status(o1.id, "failed")
        o2 = await order_repo.create_order(
            idempotency_key="snipe-186-round-4",
            pid=186,
            trigger_source="pid_rule",
            mode="dry_run",
            status="queued",
        )
        assert o2.id != o1.id

        # Events & exponential backoff deliveries
        evt_repo = EventRepository(session)
        deliv_repo = NotificationDeliveryRepository(session)
        evt = await evt_repo.create_event(
            kind="restock",
            severity="success",
            pid=186,
            title="MALIBU 补货",
            channels=["telegram", "bark"],
        )
        due = await deliv_repo.list_due_deliveries()
        assert len(due) == 2
        await deliv_repo.mark_sent(due[0].id)
        for _ in range(5):
            updated_d = await deliv_repo.mark_failed_or_retry(due[1].id, "HTTP 502")
        assert updated_d is not None and updated_d.status == "failed"


async def test_alembic_pre_upgrade_vacuum_into_backup_and_5_snapshot_retention(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "upgrade_test"
    db_path = data_dir / "sniper.db"
    backups_dir = data_dir / "backups"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Fresh empty DB migration does NOT create unnecessary backup
    first_backup = await run_startup_migrations(db_path, backups_dir=backups_dir)
    assert first_backup is None
    assert db_path.is_file()

    # Re-running at head is a no-op
    noop_backup = await run_startup_migrations(db_path, backups_dir=backups_dir)
    assert noop_backup is None

    # Simulate an existing DB at an older revision -> must trigger VACUUM INTO backup before upgrade
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DELETE FROM alembic_version;")
        conn.commit()
    finally:
        conn.close()

    snap = await run_startup_migrations(db_path, backups_dir=backups_dir)
    assert snap is not None
    assert snap.is_file()
    assert snap.name.startswith("sniper_pre_0001_initial_")

    # Verify backup snapshot is a valid standalone SQLite DB
    b_conn = sqlite3.connect(str(snap))
    try:
        tables = {
            r[0]
            for r in b_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table';"
            ).fetchall()
        }
    finally:
        b_conn.close()
    assert "products" in tables and "orders" in tables

    # Create 6 more snapshots -> retention policy must keep strictly the latest 5
    for idx in range(6):
        backup_sqlite_vacuum_into(db_path, backups_dir, f"rev{idx}", retain_count=5)

    retained = sorted(backups_dir.glob("sniper_pre_*.db"))
    assert len(retained) == 5


class _MockLoopbackTargetServer:
    """Tiny local 127.0.0.1 HTTP target server for offline proxy bridge verification."""

    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self.port: int = 0
        self.hits: int = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            hdr = await reader.readuntil(b"\r\n\r\n")
            req_line = hdr.split(b"\r\n", 1)[0].decode("latin-1")
            self.hits += 1
            body = f"TARGET_OK:{req_line}".encode("utf-8")
            resp = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            writer.write(resp)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()


class _MockAuthenticatedHttpProxy:
    """Local 127.0.0.1 HTTP/CONNECT proxy enforcing Proxy-Authorization Basic auth."""

    def __init__(self, username: str, password: str) -> None:
        self.expected_auth = "Basic " + base64.b64encode(
            f"{username}:{password}".encode("utf-8")
        ).decode("ascii")
        self._server: asyncio.Server | None = None
        self.port: int = 0
        self.authed_requests: int = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        up_writer: asyncio.StreamWriter | None = None
        try:
            hdr_bytes = await reader.readuntil(b"\r\n\r\n")
            lines = hdr_bytes[:-4].decode("latin-1").split("\r\n")
            auth_val = ""
            for h in lines[1:]:
                if h.lower().startswith("proxy-authorization:"):
                    auth_val = h.split(":", 1)[1].strip()
                    break
            if auth_val != self.expected_auth:
                writer.write(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="mock"\r\n'
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                return

            self.authed_requests += 1
            method, target, version = lines[0].split(" ")
            if method.upper() == "CONNECT":
                host, port_s = target.rsplit(":", 1)
                up_reader, up_writer = await asyncio.open_connection(host, int(port_s))
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await asyncio.gather(
                    _copy_bytes(reader, up_writer),
                    _copy_bytes(up_reader, writer),
                )
            else:
                parsed = urlsplit(target)
                up_reader, up_writer = await asyncio.open_connection(
                    parsed.hostname, parsed.port or 80
                )
                path = parsed.path or "/"
                if parsed.query:
                    path = f"{path}?{parsed.query}"
                fwd = f"{method} {path} {version}\r\n" + "\r\n".join(
                    h
                    for h in lines[1:]
                    if not h.lower().startswith("proxy-authorization:")
                ) + "\r\n\r\n"
                up_writer.write(fwd.encode("latin-1"))
                await up_writer.drain()
                await _copy_bytes(up_reader, writer)
        finally:
            if up_writer is not None:
                up_writer.close()
            writer.close()


class _MockAuthenticatedSocks5Proxy:
    """Local 127.0.0.1 RFC 1928 + RFC 1929 username/password SOCKS5 proxy."""

    def __init__(self, username: str, password: str) -> None:
        self.username = username.encode("utf-8")
        self.password = password.encode("utf-8")
        self._server: asyncio.Server | None = None
        self.port: int = 0
        self.authed_tunnels: int = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        up_writer: asyncio.StreamWriter | None = None
        try:
            ver, nmethods = await reader.readexactly(2)
            methods = await reader.readexactly(nmethods)
            if ver != 5 or 0x02 not in methods:
                writer.write(b"\x05\xff")
                await writer.drain()
                return
            writer.write(b"\x05\x02")
            await writer.drain()

            _aver, ulen = await reader.readexactly(2)
            user = await reader.readexactly(ulen)
            plen = (await reader.readexactly(1))[0]
            pw = await reader.readexactly(plen)
            if user != self.username or pw != self.password:
                writer.write(b"\x01\x01")
                await writer.drain()
                return
            writer.write(b"\x01\x00")
            await writer.drain()

            _v, cmd, _rsv, atyp = await reader.readexactly(4)
            if cmd != 1:
                return
            if atyp == 1:
                raw_ip = await reader.readexactly(4)
                host = ".".join(str(b) for b in raw_ip)
            elif atyp == 3:
                dlen = (await reader.readexactly(1))[0]
                host = (await reader.readexactly(dlen)).decode("ascii")
            else:
                return
            port = struct.unpack("!H", await reader.readexactly(2))[0]

            up_reader, up_writer = await asyncio.open_connection(host, port)
            self.authed_tunnels += 1
            writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
            await writer.drain()
            await asyncio.gather(
                _copy_bytes(reader, up_writer),
                _copy_bytes(up_reader, writer),
            )
        finally:
            if up_writer is not None:
                up_writer.close()
            writer.close()


async def _copy_bytes(
    src: asyncio.StreamReader,
    dst: asyncio.StreamWriter,
) -> None:
    try:
        while chunk := await src.read(16384):
            dst.write(chunk)
            await dst.drain()
    except Exception:
        pass
    finally:
        try:
            if dst.can_write_eof():
                dst.write_eof()
        except Exception:
            pass


async def test_local_proxy_bridge_http_connect_and_socks5_upstreams() -> None:
    target = _MockLoopbackTargetServer()
    http_upstream = _MockAuthenticatedHttpProxy("dmit_u", "secret_p")
    socks_upstream = _MockAuthenticatedSocks5Proxy("socks_u", "socks_p")
    await target.start()
    await http_upstream.start()
    await socks_upstream.start()

    bridge_http = LocalProxyBridge(
        f"http://dmit_u:secret_p@127.0.0.1:{http_upstream.port}"
    )
    bridge_socks = LocalProxyBridge(
        f"socks5://socks_u:socks_p@127.0.0.1:{socks_upstream.port}"
    )
    try:
        local_http_url = await bridge_http.start()
        local_socks_url = await bridge_socks.start()

        # 1. Plain HTTP forwarding via authenticated HTTP upstream
        async with httpx.AsyncClient(proxy=local_http_url, trust_env=False) as client:
            r1 = await client.get(f"http://127.0.0.1:{target.port}/hello-http")
            assert r1.status_code == 200
            assert "TARGET_OK:GET /hello-http" in r1.text

        # 2. HTTP CONNECT tunnel via authenticated HTTP upstream
        cr, cw = await asyncio.open_connection("127.0.0.1", bridge_http.port)
        try:
            cw.write(
                f"CONNECT 127.0.0.1:{target.port} HTTP/1.1\r\nHost: 127.0.0.1:{target.port}\r\n\r\n".encode(
                    "ascii"
                )
            )
            await cw.drain()
            est = await cr.readuntil(b"\r\n\r\n")
            assert b"200 Connection Established" in est
            cw.write(b"GET /via-connect HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            await cw.drain()
            tunneled_resp = await cr.read()
            assert b"TARGET_OK:GET /via-connect" in tunneled_resp
        finally:
            cw.close()

        assert http_upstream.authed_requests == 2

        # 3. Plain HTTP & SOCKS5 client forwarding via authenticated SOCKS5 upstream
        async with httpx.AsyncClient(proxy=local_socks_url, trust_env=False) as client:
            r2 = await client.get(f"http://127.0.0.1:{target.port}/hello-socks")
            assert r2.status_code == 200
            assert "TARGET_OK:GET /hello-socks" in r2.text

        async with httpx.AsyncClient(
            proxy=f"socks5://127.0.0.1:{bridge_socks.port}", trust_env=False
        ) as client:
            r3 = await client.get(f"http://127.0.0.1:{target.port}/socks-to-socks")
            assert r3.status_code == 200
            assert "TARGET_OK:GET /socks-to-socks" in r3.text

        assert socks_upstream.authed_tunnels == 2
        assert target.hits == 4
    finally:
        await bridge_http.stop()
        await bridge_socks.stop()
        await socks_upstream.stop()
        await http_upstream.stop()
        await target.stop()


def test_xvfb_supervisor_platform_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    sup = XvfbSupervisor(display=":99", enable_xvfb=True)
    monkeypatch.setattr("backend.infra.browser.xvfb.sys.platform", "win32")
    assert sup.should_start() is False

    monkeypatch.setattr("backend.infra.browser.xvfb.sys.platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    assert sup.should_start() is True

    monkeypatch.setenv("DISPLAY", ":0")
    assert sup.should_start() is False


def test_dec02_and_dec04_static_compliance_in_browser_layer() -> None:
    """Static guard: browser layer never imports requests/httpx and never auto-clicks Turnstile."""
    browser_dir = Path(__file__).resolve().parents[2] / "backend" / "infra" / "browser"
    for py_file in browser_dir.glob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "import requests" not in src
        assert "import httpx" not in src
        assert "verify_cf(" not in src


async def test_extended_pre280_catalog_seeding_hydrates_full_specs(
    tmp_path: Path,
) -> None:
    """Verify `seed_database(..., include_extended_catalog=True)` loads verified <= 274 DMIT catalog with full hardware specs."""
    cfg = Settings(
        DATA_DIR=tmp_path / "ext_seed_data",
        ADMIN_PASSWORD="ExtSeedPassword!2026",
        DMIT_BASE_URL="http://127.0.0.1:18999",
    )
    cfg.ensure_master_key()
    await run_startup_migrations(cfg)
    db = DatabaseManager(cfg)
    secret_mgr = SecretManager.from_settings(cfg)
    try:
        async with db.session() as session:
            summary = await seed_database(
                session,
                cfg,
                secret_mgr,
                include_extended_catalog=True,
            )
            assert len(summary["extended_upserted_pids"]) >= 85
            all_products = await ProductRepository(session).list_products()
            assert len(all_products) >= 95
            assert all(p.pid < 275 for p in all_products)
            assert all(
                (p.cpu_cores or 0) > 0
                and (p.ram_gb or 0) > 0
                and (p.disk_gb or 0) > 0
                and (p.traffic_gb or 0) > 0
                and (p.port_gbps or 0) > 0
                for p in all_products
            )
            f_state = await FrontierStateRepository(session).get_state()
            assert f_state.max_known_valid_pid == 274
    finally:
        await db.dispose()
