"""Local loopback proxy bridge (SPK-02) forwarding HTTP, HTTPS CONNECT, and SOCKS5 to authenticated upstream proxies."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import ssl
import struct
from urllib.parse import unquote, urlsplit

logger = logging.getLogger(__name__)


class ProxyBridgeError(Exception):
    """Raised when upstream proxy connection or authentication fails."""


class ProxyUpstreamAuthError(ProxyBridgeError):
    """Raised when the upstream proxy rejects credentials (407 or SOCKS5 auth failure)."""


class LocalProxyBridge:
    """Loopback 127.0.0.1:<ephemeral_port> proxy forwarding to an authenticated upstream proxy.

    Allows persistent Chrome `user_data_dir` to pass `--proxy-server=http://127.0.0.1:<port>`
    without losing main profile cookies or triggering 407 dialogs.
    """

    def __init__(
        self,
        upstream_url: str,
        *,
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
        connect_timeout_s: float = 15.0,
    ) -> None:
        if listen_host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(
                "LocalProxyBridge must bind strictly to loopback (127.0.0.1)"
            )
        parsed = urlsplit(upstream_url.strip())
        scheme = (parsed.scheme or "").lower()
        if scheme not in {"http", "https", "socks5", "socks5h"}:
            raise ValueError(f"Unsupported upstream proxy scheme: {scheme!r}")
        if not parsed.hostname or not parsed.port:
            raise ValueError("Upstream proxy URL must include host and port")

        self.upstream_url = upstream_url.strip()
        self.upstream_scheme = scheme
        self.upstream_host = parsed.hostname
        self.upstream_port = int(parsed.port)
        self.username = unquote(parsed.username) if parsed.username is not None else ""
        self.password = unquote(parsed.password) if parsed.password is not None else ""
        self.has_auth = bool(parsed.username is not None or parsed.password is not None)

        self._listen_host = listen_host
        self._requested_port = listen_port
        self._connect_timeout_s = connect_timeout_s
        self._server: asyncio.Server | None = None
        self._bound_port: int = 0
        self._active_tasks: set[asyncio.Task[None]] = set()

    @staticmethod
    def requires_bridge(proxy_url: str) -> bool:
        """Return True if proxy_url needs local bridging (has user:pass or socks5h scheme)."""
        cleaned = proxy_url.strip()
        if not cleaned:
            return False
        parsed = urlsplit(cleaned)
        if parsed.username is not None or parsed.password is not None:
            return True
        return (parsed.scheme or "").lower() in {"socks5h", "https"}

    @property
    def port(self) -> int:
        return self._bound_port

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._bound_port > 0

    @property
    def local_proxy_url(self) -> str:
        if not self.is_running:
            raise RuntimeError("LocalProxyBridge has not been started")
        return f"http://{self._listen_host}:{self._bound_port}"

    def _basic_auth_header_value(self) -> str:
        token = f"{self.username}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(token).decode("ascii")

    async def start(self) -> str:
        if self.is_running:
            return self.local_proxy_url

        self._server = await asyncio.start_server(
            self._on_client_connected,
            host=self._listen_host,
            port=self._requested_port,
        )
        sockets = self._server.sockets or []
        if not sockets:
            raise RuntimeError("LocalProxyBridge failed to bind socket")
        self._bound_port = int(sockets[0].getsockname()[1])
        logger.info(
            "Started LocalProxyBridge on %s:%d -> %s://%s:%d (auth=%s)",
            self._listen_host,
            self._bound_port,
            self.upstream_scheme,
            self.upstream_host,
            self.upstream_port,
            self.has_auth,
        )
        return self.local_proxy_url

    async def stop(self) -> None:
        server = self._server
        self._server = None
        self._bound_port = 0
        if server is not None:
            server.close()
            abort_clients = getattr(server, "abort_clients", None)
            if callable(abort_clients):
                abort_clients()
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=1.0)
            except TimeoutError:
                pass

        if self._active_tasks:
            tasks = list(self._active_tasks)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._active_tasks.clear()

    def _on_client_connected(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.create_task(self._handle_client(client_reader, client_writer))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    async def _open_raw_upstream_socket(
        self,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        ssl_ctx = (
            ssl.create_default_context() if self.upstream_scheme == "https" else None
        )
        return await asyncio.wait_for(
            asyncio.open_connection(
                self.upstream_host,
                self.upstream_port,
                ssl=ssl_ctx,
            ),
            timeout=self._connect_timeout_s,
        )

    async def _open_upstream_tunnel(
        self,
        target_host: str,
        target_port: int,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Establish a raw TCP stream to (target_host, target_port) via upstream proxy."""
        up_reader, up_writer = await self._open_raw_upstream_socket()
        try:
            if self.upstream_scheme in {"socks5", "socks5h"}:
                await self._handshake_upstream_socks5(
                    up_reader, up_writer, target_host, target_port
                )
            else:
                await self._handshake_upstream_http_connect(
                    up_reader, up_writer, target_host, target_port
                )
            return up_reader, up_writer
        except Exception:
            await _safe_close_writer(up_writer)
            raise

    async def _handshake_upstream_socks5(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        target_host: str,
        target_port: int,
    ) -> None:
        if self.has_auth:
            writer.write(b"\x05\x02\x00\x02")
        else:
            writer.write(b"\x05\x01\x00")
        await writer.drain()

        ver, method = await asyncio.wait_for(
            reader.readexactly(2), timeout=self._connect_timeout_s
        )
        if ver != 0x05:
            raise ProxyBridgeError(f"Invalid SOCKS5 version from upstream: {ver}")
        if method == 0xFF:
            raise ProxyUpstreamAuthError("Upstream SOCKS5 proxy rejected auth methods")
        if method == 0x02:
            u_bytes = self.username.encode("utf-8")
            p_bytes = self.password.encode("utf-8")
            if len(u_bytes) > 255 or len(p_bytes) > 255:
                raise ValueError("SOCKS5 username/password exceeds 255 bytes")
            writer.write(
                b"\x01"
                + bytes([len(u_bytes)])
                + u_bytes
                + bytes([len(p_bytes)])
                + p_bytes
            )
            await writer.drain()
            _auth_ver, auth_status = await asyncio.wait_for(
                reader.readexactly(2), timeout=self._connect_timeout_s
            )
            if auth_status != 0x00:
                raise ProxyUpstreamAuthError(
                    f"Upstream SOCKS5 authentication failed (status={auth_status})"
                )
        elif method != 0x00:
            raise ProxyBridgeError(f"Unsupported SOCKS5 auth method: {method}")

        # Build SOCKS5 CONNECT command
        addr_payload: bytes
        try:
            ip_obj = ipaddress.ip_address(target_host)
            if isinstance(ip_obj, ipaddress.IPv4Address):
                addr_payload = b"\x01" + ip_obj.packed
            else:
                addr_payload = b"\x04" + ip_obj.packed
        except ValueError:
            host_bytes = target_host.encode("idna")
            if len(host_bytes) > 255:
                raise ProxyBridgeError("Target hostname too long for SOCKS5")
            addr_payload = b"\x03" + bytes([len(host_bytes)]) + host_bytes

        req = b"\x05\x01\x00" + addr_payload + struct.pack("!H", target_port)
        writer.write(req)
        await writer.drain()

        resp_hdr = await asyncio.wait_for(
            reader.readexactly(4), timeout=self._connect_timeout_s
        )
        r_ver, rep, _rsv, atyp = resp_hdr
        if r_ver != 0x05 or rep != 0x00:
            raise ProxyBridgeError(
                f"Upstream SOCKS5 CONNECT failed for {target_host}:{target_port} (rep={rep})"
            )

        if atyp == 0x01:
            await reader.readexactly(4 + 2)
        elif atyp == 0x03:
            alen = (await reader.readexactly(1))[0]
            await reader.readexactly(alen + 2)
        elif atyp == 0x04:
            await reader.readexactly(16 + 2)
        else:
            raise ProxyBridgeError(f"Unknown SOCKS5 address type in reply: {atyp}")

    async def _handshake_upstream_http_connect(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        target_host: str,
        target_port: int,
    ) -> None:
        authority = (
            f"[{target_host}]:{target_port}"
            if ":" in target_host and not target_host.startswith("[")
            else f"{target_host}:{target_port}"
        )
        lines = [
            f"CONNECT {authority} HTTP/1.1",
            f"Host: {authority}",
            "Proxy-Connection: keep-alive",
        ]
        if self.has_auth:
            lines.append(f"Proxy-Authorization: {self._basic_auth_header_value()}")
        raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        writer.write(raw_req)
        await writer.drain()

        header_block = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"), timeout=self._connect_timeout_s
        )
        status_line = header_block.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        parts = status_line.split(" ", 2)
        status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 502
        if status_code == 407:
            raise ProxyUpstreamAuthError("Upstream HTTP proxy returned 407 Auth Required")
        if status_code != 200:
            raise ProxyBridgeError(
                f"Upstream HTTP CONNECT failed with status {status_code}: {status_line}"
            )

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        up_writer: asyncio.StreamWriter | None = None
        try:
            first_byte = await asyncio.wait_for(
                client_reader.readexactly(1), timeout=self._connect_timeout_s
            )
            if first_byte == b"\x05":
                up_writer = await self._handle_incoming_socks5(
                    client_reader, client_writer
                )
            else:
                up_writer = await self._handle_incoming_http(
                    first_byte, client_reader, client_writer
                )
        except (
            asyncio.IncompleteReadError,
            ConnectionError,
            TimeoutError,
            asyncio.CancelledError,
        ):
            pass
        except ProxyBridgeError as exc:
            logger.warning("Proxy bridge forwarding error: %s", exc)
        except Exception:
            logger.debug("Unhandled exception in LocalProxyBridge client task", exc_info=True)
        finally:
            await _safe_close_writer(up_writer)
            await _safe_close_writer(client_writer)

    async def _handle_incoming_socks5(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> asyncio.StreamWriter | None:
        """Accept local unauthenticated SOCKS5 client and tunnel via upstream proxy."""
        nmethods = (await client_reader.readexactly(1))[0]
        methods = await client_reader.readexactly(nmethods)
        if 0x00 not in methods:
            client_writer.write(b"\x05\xff")
            await client_writer.drain()
            return None

        client_writer.write(b"\x05\x00")
        await client_writer.drain()

        ver, cmd, _rsv, atyp = await client_reader.readexactly(4)
        if ver != 0x05 or cmd != 0x01:
            client_writer.write(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
            await client_writer.drain()
            return None

        if atyp == 0x01:
            target_host = str(ipaddress.IPv4Address(await client_reader.readexactly(4)))
        elif atyp == 0x03:
            dlen = (await client_reader.readexactly(1))[0]
            target_host = (await client_reader.readexactly(dlen)).decode("idna")
        elif atyp == 0x04:
            target_host = str(ipaddress.IPv6Address(await client_reader.readexactly(16)))
        else:
            client_writer.write(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
            await client_writer.drain()
            return None

        target_port = struct.unpack("!H", await client_reader.readexactly(2))[0]

        try:
            up_reader, up_writer = await self._open_upstream_tunnel(
                target_host, target_port
            )
        except Exception:
            client_writer.write(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
            await client_writer.drain()
            raise

        client_writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        await client_writer.drain()
        await _pipe_bidirectional(client_reader, client_writer, up_reader, up_writer)
        return up_writer

    async def _handle_incoming_http(
        self,
        first_byte: bytes,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> asyncio.StreamWriter | None:
        rest_header = await asyncio.wait_for(
            client_reader.readuntil(b"\r\n\r\n"),
            timeout=self._connect_timeout_s,
        )
        header_bytes = first_byte + rest_header
        header_text = header_bytes[:-4].decode("latin-1")
        lines = header_text.split("\r\n")
        req_line = lines[0]
        parts = req_line.split(" ")
        if len(parts) != 3:
            client_writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            await client_writer.drain()
            return None

        method, target, version = parts

        # 1. HTTPS / WS CONNECT tunnel
        if method.upper() == "CONNECT":
            target_host, target_port = _parse_host_port(target, default_port=443)
            try:
                up_reader, up_writer = await self._open_upstream_tunnel(
                    target_host, target_port
                )
            except ProxyUpstreamAuthError:
                client_writer.write(
                    b"HTTP/1.1 502 Upstream Proxy Auth Failed\r\nConnection: close\r\n\r\n"
                )
                await client_writer.drain()
                raise
            except Exception:
                client_writer.write(
                    b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n"
                )
                await client_writer.drain()
                raise

            client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_writer.drain()
            await _pipe_bidirectional(client_reader, client_writer, up_reader, up_writer)
            return up_writer

        # 2. Plain HTTP proxy request
        if self.upstream_scheme in {"http", "https"}:
            up_reader, up_writer = await self._open_raw_upstream_socket()
            filtered_headers = [
                h
                for h in lines[1:]
                if not h.lower().startswith("proxy-authorization:")
            ]
            if self.has_auth:
                filtered_headers.append(
                    f"Proxy-Authorization: {self._basic_auth_header_value()}"
                )
            rebuilt = (
                "\r\n".join([req_line, *filtered_headers]) + "\r\n\r\n"
            ).encode("latin-1")
            up_writer.write(rebuilt)
            await up_writer.drain()
            await _pipe_bidirectional(client_reader, client_writer, up_reader, up_writer)
            return up_writer

        # 3. Plain HTTP request forwarded through upstream SOCKS5 tunnel
        target_host, target_port, origin_target = _extract_http_target(target, lines[1:])
        try:
            up_reader, up_writer = await self._open_upstream_tunnel(
                target_host, target_port
            )
        except Exception:
            client_writer.write(
                b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n"
            )
            await client_writer.drain()
            raise

        cleaned_headers: list[str] = []
        for h in lines[1:]:
            lower_h = h.lower()
            if lower_h.startswith("proxy-authorization:"):
                continue
            if lower_h.startswith("proxy-connection:"):
                val = h.split(":", 1)[1].strip()
                cleaned_headers.append(f"Connection: {val}")
                continue
            cleaned_headers.append(h)

        origin_req_line = f"{method} {origin_target} {version}"
        rebuilt = (
            "\r\n".join([origin_req_line, *cleaned_headers]) + "\r\n\r\n"
        ).encode("latin-1")
        up_writer.write(rebuilt)
        await up_writer.drain()
        await _pipe_bidirectional(client_reader, client_writer, up_reader, up_writer)
        return up_writer


def _parse_host_port(authority: str, *, default_port: int) -> tuple[str, int]:
    cleaned = authority.strip()
    if cleaned.startswith("["):
        end_bracket = cleaned.find("]")
        if end_bracket != -1:
            host = cleaned[1:end_bracket]
            rest = cleaned[end_bracket + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                return host, int(rest[1:])
            return host, default_port
    if ":" in cleaned:
        host_part, port_part = cleaned.rsplit(":", 1)
        if port_part.isdigit():
            return host_part, int(port_part)
    return cleaned, default_port


def _extract_http_target(
    request_target: str,
    header_lines: list[str],
) -> tuple[str, int, str]:
    parsed = urlsplit(request_target)
    if parsed.scheme and parsed.hostname:
        default_port = 443 if parsed.scheme.lower() == "https" else 80
        port = parsed.port or default_port
        path = parsed.path or "/"
        origin_target = f"{path}?{parsed.query}" if parsed.query else path
        return parsed.hostname, port, origin_target

    host_header = ""
    for line in header_lines:
        if line.lower().startswith("host:"):
            host_header = line.split(":", 1)[1].strip()
            break
    if not host_header:
        raise ProxyBridgeError("Missing Host header in plain HTTP proxy request")
    host, port = _parse_host_port(host_header, default_port=80)
    return host, port, request_target or "/"


async def _pump_stream(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError, OSError):
        pass
    finally:
        try:
            if writer.can_write_eof():
                writer.write_eof()
        except (OSError, RuntimeError):
            pass


async def _pipe_bidirectional(
    c_reader: asyncio.StreamReader,
    c_writer: asyncio.StreamWriter,
    u_reader: asyncio.StreamReader,
    u_writer: asyncio.StreamWriter,
) -> None:
    t1 = asyncio.create_task(_pump_stream(c_reader, u_writer))
    t2 = asyncio.create_task(_pump_stream(u_reader, c_writer))
    try:
        await asyncio.gather(t1, t2)
    finally:
        for t in (t1, t2):
            if not t.done():
                t.cancel()


async def _safe_close_writer(writer: asyncio.StreamWriter | None) -> None:
    if writer is None:
        return
    try:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
    except Exception:
        pass
