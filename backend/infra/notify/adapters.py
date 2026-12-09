"""Outbound notification adapters (Telegram, iOS Bark, Feishu/DingTalk/Discord/Slack/ntfy/JSON Webhook)."""

from __future__ import annotations

import base64
from collections.abc import Iterable
from dataclasses import dataclass, field
import html
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx


class NotificationDeliveryError(Exception):
    """Raised when an outbound notification channel rejects delivery or fails receipt check."""


_URL_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"bot\d{5,15}:[A-Za-z0-9_-]{15,}", re.IGNORECASE),
    re.compile(r"\btk_[A-Za-z0-9]{10,}\b"),
    re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE),
    re.compile(r"socks5h?://[^\s\"'<>]+", re.IGNORECASE),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/-]+=*", re.IGNORECASE),
    re.compile(r"Basic\s+[A-Za-z0-9+/=]{8,}", re.IGNORECASE),
)


def assert_not_dmit_host(url: str) -> None:
    """DEC-04 hard boundary: httpx must NEVER connect to dmit.io."""
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    if host == "dmit.io" or host.endswith(".dmit.io"):
        raise ValueError("DEC-04 violation: httpx is strictly forbidden from accessing dmit.io")


def redact_sensitive_text(
    text: str,
    secrets_to_redact: Iterable[str] = (),
) -> str:
    """Scrub all tokens, webhook URLs, Bark keys, and credentials from error logs/DB summaries."""
    if not text:
        return ""
    sanitized = str(text)
    for secret in secrets_to_redact:
        cleaned = (secret or "").strip()
        if len(cleaned) >= 4:
            sanitized = sanitized.replace(cleaned, "[REDACTED]")
            parsed = urlsplit(cleaned)
            if parsed.path and len(parsed.path.strip("/")) >= 6:
                sanitized = sanitized.replace(parsed.path.strip("/"), "[REDACTED_PATH]")

    for pattern in _URL_SECRET_PATTERNS:
        sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized


@dataclass(slots=True, frozen=True)
class NotificationPayload:
    """Normalized notification payload across Telegram, Bark, and Webhook channels."""

    kind: str
    severity: str
    title: str
    message: str
    event_id: int | None = None
    pid: int | None = None
    order_id: int | None = None
    product_name: str = ""
    region_code: str = ""
    line_tier: str = ""
    value_score: int | None = None
    value_grade: str = ""
    annual_usd: str | float | None = None
    order_usd: str | float | None = None
    action_url: str = ""
    invoice_url: str = ""
    ts: int = field(default_factory=lambda: int(time.time()))

    @property
    def primary_url(self) -> str:
        return self.invoice_url or self.action_url or ""

    def format_rich_text(self) -> str:
        """Human-readable structured summary with model, line, price, score, and URL."""
        icon_map = {
            "critical": "🚨",
            "warning": "⚠️",
            "success": "✅",
            "info": "📡",
        }
        icon = icon_map.get(self.severity, "📡")
        lines = [f"{icon} [{self.kind.upper()}] {self.title}"]
        meta_parts: list[str] = []
        if self.pid is not None:
            meta_parts.append(f"PID #{self.pid}")
        if self.product_name:
            meta_parts.append(self.product_name)
        if self.region_code or self.line_tier:
            tier_label = {
                "pro": "CN2 GIA (Pro)",
                "eb": "CMIN2 (EB)",
                "t1": "Tier 1",
            }.get(self.line_tier.lower(), self.line_tier.upper())
            loc = " · ".join(p for p in (self.region_code, tier_label) if p)
            if loc:
                meta_parts.append(loc)
        if meta_parts:
            lines.append("机型: " + " | ".join(meta_parts))

        price_parts: list[str] = []
        if self.order_usd is not None and str(self.order_usd) != "":
            price_parts.append(f"账期实付: ${self.order_usd} USD")
        if self.annual_usd is not None and str(self.annual_usd) != "":
            price_parts.append(f"折算年付: ${self.annual_usd}/yr")
        if self.value_score is not None and self.value_score > 0:
            grade_suffix = f" ({self.value_grade})" if self.value_grade else ""
            price_parts.append(f"性价比: {self.value_score}分{grade_suffix}")
        if price_parts:
            lines.append("估值: " + " · ".join(price_parts))

        if self.message:
            lines.append(self.message)
        if self.primary_url:
            lines.append(f"链接: {self.primary_url}")
        return "\n".join(lines)


def _is_public_http_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlsplit(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


class TelegramAdapter:
    """Outbound Telegram Bot sendMessage adapter with inline buttons & thread support."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        api_base_url: str = "https://api.telegram.org",
    ) -> None:
        self._client = client
        self._api_base_url = api_base_url.rstrip("/")

    async def send(
        self,
        payload: NotificationPayload,
        *,
        bot_token: str,
        chat_id: str,
        thread_id: str = "",
    ) -> dict[str, Any]:
        if not bot_token.strip() or not chat_id.strip():
            raise NotificationDeliveryError("Telegram bot_token or chat_id is not configured")

        endpoint = f"{self._api_base_url}/bot{bot_token.strip()}/sendMessage"
        assert_not_dmit_host(endpoint)

        text_body = html.escape(payload.format_rich_text())
        body: dict[str, Any] = {
            "chat_id": chat_id.strip(),
            "text": text_body,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if thread_id.strip().isdigit():
            body["message_thread_id"] = int(thread_id.strip())

        inline_rows: list[list[dict[str, str]]] = []
        if _is_public_http_url(payload.invoice_url):
            inline_rows.append(
                [{"text": "💳 前往支付账单", "url": payload.invoice_url}]
            )
        elif payload.kind in {"restock", "new_pid", "promo"} and payload.pid is not None:
            inline_rows.append(
                [
                    {"text": "🔔 加入盯盘", "callback_data": f"watch:{payload.pid}"},
                    {"text": "⚡ 立即抢购", "callback_data": f"snipe:{payload.pid}"},
                ]
            )
            if _is_public_http_url(payload.action_url):
                inline_rows.append(
                    [{"text": "🌐 打开购买页", "url": payload.action_url}]
                )
        elif _is_public_http_url(payload.action_url):
            inline_rows.append(
                [{"text": "🔗 查看详情", "url": payload.action_url}]
            )

        if inline_rows:
            body["reply_markup"] = {"inline_keyboard": inline_rows}

        resp = await self._client.post(endpoint, json=body, timeout=15.0)
        if resp.status_code >= 400:
            raise NotificationDeliveryError(
                f"Telegram API returned HTTP {resp.status_code}"
            )
        data = resp.json()
        if not isinstance(data, dict) or data.get("ok") is not True:
            desc = data.get("description", "unknown telegram error") if isinstance(data, dict) else "invalid json"
            raise NotificationDeliveryError(f"Telegram API rejected message: {desc}")
        return data


class BarkAdapter:
    """Outbound iOS Bark push adapter supporting timeSensitive/critical levels and click URL."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def send(
        self,
        payload: NotificationPayload,
        *,
        bark_url: str,
        default_level: str = "timeSensitive",
    ) -> dict[str, Any]:
        cleaned = bark_url.strip()
        if not cleaned:
            raise NotificationDeliveryError("BARK_URL is not configured")
        assert_not_dmit_host(cleaned)

        parsed = urlsplit(cleaned)
        if not parsed.scheme or not parsed.netloc:
            raise NotificationDeliveryError("Invalid BARK_URL format")

        path_parts = [seg for seg in parsed.path.split("/") if seg]
        base_origin = f"{parsed.scheme}://{parsed.netloc}"

        if path_parts and path_parts[-1].lower() != "push":
            device_key = path_parts[0]
            prefix = "/".join(path_parts[:-1]) if len(path_parts) > 1 else ""
            endpoint = f"{base_origin}/{prefix}/push" if prefix else f"{base_origin}/push"
        else:
            device_key = ""
            endpoint = cleaned

        assert_not_dmit_host(endpoint)

        level = default_level or "timeSensitive"
        if payload.severity == "critical" or (
            payload.kind == "snipe_order" and payload.invoice_url
        ):
            if default_level == "critical":
                level = "critical"

        json_body: dict[str, Any] = {
            "title": payload.title,
            "body": payload.format_rich_text(),
            "group": "DMIT",
            "level": level,
        }
        if device_key:
            json_body["device_key"] = device_key
        if payload.primary_url:
            json_body["url"] = payload.primary_url

        resp = await self._client.post(endpoint, json=json_body, timeout=15.0)
        if resp.status_code >= 400:
            raise NotificationDeliveryError(f"Bark returned HTTP {resp.status_code}")

        if resp.content:
            try:
                data = resp.json()
                if isinstance(data, dict) and "code" in data and int(data["code"]) != 200:
                    raise NotificationDeliveryError(
                        f"Bark error code={data.get('code')}: {data.get('message', '')}"
                    )
                return data if isinstance(data, dict) else {"code": 200}
            except ValueError:
                pass
        return {"code": 200}


def _encode_ntfy_header_utf8(value: str) -> str:
    """Encode HTTP header value for ntfy using RFC 2047 UTF-8 Base64 when non-ASCII."""
    cleaned = re.sub(r"[\r\n]+", " ", value or "").strip()
    if not cleaned:
        return ""
    if cleaned.isascii():
        return cleaned
    b64 = base64.b64encode(cleaned.encode("utf-8")).decode("ascii")
    return f"=?UTF-8?B?{b64}?="


def _build_ntfy_auth_header(ntfy_token: str) -> str:
    """Normalize ntfy auth credentials (`tk_...`, `Bearer ...`, `Basic ...`, or `user:pass`)."""
    cleaned = (ntfy_token or "").strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        return ""
    lower = cleaned.lower()
    if lower.startswith("bearer "):
        tok = cleaned[7:].strip()
        return f"Bearer {tok}" if tok else ""
    if lower.startswith("basic "):
        creds = cleaned[6:].strip()
        return f"Basic {creds}" if creds else ""
    if ":" in cleaned and not cleaned.startswith("tk_"):
        b64 = base64.b64encode(cleaned.encode("utf-8")).decode("ascii")
        return f"Basic {b64}"
    return f"Bearer {cleaned}"


class WebhookAdapter:
    """Adaptive outbound Webhook adapter for Feishu, DingTalk, Discord, Slack, ntfy, and JSON."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    @staticmethod
    def detect_provider(webhook_url: str, webhook_format: str = "json") -> str:
        parsed = urlsplit(webhook_url.strip())
        host = (parsed.hostname or "").lower()
        path = parsed.path.lower()
        if "feishu.cn" in host or "larksuite.com" in host:
            return "feishu"
        if "dingtalk.com" in host:
            return "dingtalk"
        if ("discord.com" in host or "discordapp.com" in host) and "/api/webhooks" in path:
            return "discord"
        if "hooks.slack.com" in host:
            return "slack"
        if webhook_format.strip().lower() == "ntfy":
            return "ntfy"
        if "ntfy.sh" in host or host.startswith("ntfy."):
            return "ntfy"
        return "json"

    async def send(
        self,
        payload: NotificationPayload,
        *,
        webhook_url: str,
        webhook_format: str = "json",
        ntfy_token: str = "",
    ) -> dict[str, Any]:
        cleaned = webhook_url.strip()
        if not cleaned:
            raise NotificationDeliveryError("WEBHOOK_URL is not configured")
        assert_not_dmit_host(cleaned)

        provider = self.detect_provider(cleaned, webhook_format)
        rich_text = payload.format_rich_text()

        if provider == "ntfy":
            parsed = urlsplit(cleaned)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise NotificationDeliveryError("ntfy 推送地址格式无效，请检查 WEBHOOK_URL")
            path_segments = [seg for seg in parsed.path.split("/") if seg]
            if not path_segments:
                raise NotificationDeliveryError(
                    "ntfy 推送地址缺少主题名（Topic），请在域名后补全斜杠与主题路径（如 /my-topic）"
                )
            expected_topic = path_segments[-1]

            headers: dict[str, str] = {
                "Content-Type": "text/plain; charset=utf-8",
                "Priority": (
                    "urgent"
                    if payload.severity == "critical"
                    else ("high" if payload.severity in {"success", "warning"} else "default")
                ),
            }
            encoded_title = _encode_ntfy_header_utf8(payload.title)
            if encoded_title:
                headers["Title"] = encoded_title
            if payload.primary_url:
                headers["Click"] = payload.primary_url
            auth_header = _build_ntfy_auth_header(ntfy_token)
            if auth_header:
                headers["Authorization"] = auth_header

            resp = await self._client.post(
                cleaned,
                content=rich_text.encode("utf-8"),
                headers=headers,
                timeout=15.0,
            )
            if resp.status_code >= 400:
                status_hints = {
                    400: "请求格式或主题路径无效，请确认 WEBHOOK_URL 末尾包含 /<topic> 主题名",
                    401: "认证未通过（令牌缺失、无效或已过期），请核对或重新生成 NTFY_TOKEN",
                    403: "当前令牌无权向该主题发布消息，请检查 ntfy 账户 ACL 权限或 NTFY_TOKEN",
                    404: "接收地址不存在，请核对 WEBHOOK_URL",
                    429: "触发 ntfy 速率限制，请稍后重试",
                }
                hint = status_hints.get(resp.status_code, "接收端拒绝请求")
                detail_suffix = ""
                if resp.content:
                    try:
                        err_data = resp.json()
                        if isinstance(err_data, dict):
                            err_code = err_data.get("code")
                            err_msg = str(err_data.get("error") or "").strip()
                            if err_code and err_msg:
                                detail_suffix = f" [code={err_code}: {err_msg}]"
                            elif err_msg:
                                detail_suffix = f" [{err_msg}]"
                    except ValueError:
                        pass
                raise NotificationDeliveryError(
                    f"ntfy returned HTTP {resp.status_code} · {hint}{detail_suffix}"
                )
            try:
                data = resp.json()
            except ValueError as exc:
                raise NotificationDeliveryError(
                    "ntfy 未返回有效的 JSON 消息回执，请核对 WEBHOOK_URL 是否指向 ntfy 服务"
                ) from exc
            if not isinstance(data, dict) or data.get("event") != "message":
                raise NotificationDeliveryError(
                    f"ntfy receipt validation failed: expected event=='message', got {data!r}"
                )
            returned_topic = data.get("topic")
            if isinstance(returned_topic, str) and returned_topic and returned_topic != expected_topic:
                raise NotificationDeliveryError(
                    "ntfy 返回回执的主题与配置不一致，请核对 WEBHOOK_URL 主题路径"
                )
            return data

        if provider == "feishu":
            resp = await self._client.post(
                cleaned,
                json={"msg_type": "text", "content": {"text": rich_text}},
                timeout=15.0,
            )
            if resp.status_code >= 400:
                raise NotificationDeliveryError(f"Feishu returned HTTP {resp.status_code}")
            data = resp.json()
            code = data.get("code", data.get("StatusCode", -1)) if isinstance(data, dict) else -1
            if code != 0:
                msg = data.get("msg", "") if isinstance(data, dict) else ""
                raise NotificationDeliveryError(f"Feishu business error code={code}: {msg}")
            return data

        if provider == "dingtalk":
            resp = await self._client.post(
                cleaned,
                json={"msgtype": "text", "text": {"content": rich_text}},
                timeout=15.0,
            )
            if resp.status_code >= 400:
                raise NotificationDeliveryError(f"DingTalk returned HTTP {resp.status_code}")
            data = resp.json()
            errcode = data.get("errcode", -1) if isinstance(data, dict) else -1
            if errcode != 0:
                errmsg = data.get("errmsg", "") if isinstance(data, dict) else ""
                raise NotificationDeliveryError(
                    f"DingTalk business error errcode={errcode}: {errmsg}"
                )
            return data

        if provider == "discord":
            resp = await self._client.post(
                cleaned,
                json={"content": rich_text[:2000]},
                timeout=15.0,
            )
            if resp.status_code not in {200, 204}:
                raise NotificationDeliveryError(f"Discord returned HTTP {resp.status_code}")
            return {"ok": True, "provider": "discord"}

        if provider == "slack":
            resp = await self._client.post(
                cleaned,
                json={"text": rich_text},
                timeout=15.0,
            )
            if resp.status_code >= 400:
                raise NotificationDeliveryError(f"Slack returned HTTP {resp.status_code}")
            text_resp = resp.text.strip()
            if text_resp and text_resp.startswith("{"):
                data = resp.json()
                if isinstance(data, dict) and data.get("ok") is False:
                    raise NotificationDeliveryError(
                        f"Slack rejected webhook: {data.get('error', 'unknown')}"
                    )
            return {"ok": True, "provider": "slack"}

        # Default structured JSON webhook
        structured = {
            "event_type": payload.kind,
            "severity": payload.severity,
            "event_id": payload.event_id,
            "pid": payload.pid,
            "order_id": payload.order_id,
            "product_name": payload.product_name,
            "region_code": payload.region_code,
            "line_tier": payload.line_tier,
            "value_score": payload.value_score,
            "value_grade": payload.value_grade,
            "annual_usd": payload.annual_usd,
            "order_usd": payload.order_usd,
            "title": payload.title,
            "message": payload.message,
            "action_url": payload.action_url,
            "invoice_url": payload.invoice_url,
            "ts": payload.ts,
        }
        resp = await self._client.post(cleaned, json=structured, timeout=15.0)
        if not (200 <= resp.status_code < 300):
            raise NotificationDeliveryError(f"Webhook returned HTTP {resp.status_code}")
        return {"ok": True, "provider": "json", "status_code": resp.status_code}
