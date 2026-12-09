"""Security primitives: Fernet encryption, Argon2id/scrypt hashing, HMAC cookies, tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from backend.config import Settings, normalize_fernet_key

try:
    from argon2 import PasswordHasher, Type as ArgonType
    from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

    _ARGON2_HASHER: PasswordHasher | None = PasswordHasher(
        time_cost=2,
        memory_cost=65536,
        parallelism=2,
        hash_len=32,
        salt_len=16,
        type=ArgonType.ID,
    )
except ImportError:  # pragma: no cover - fallback to stdlib hashlib.scrypt
    _ARGON2_HASHER = None
    InvalidHashError = ValueError  # type: ignore[misc,assignment]
    VerificationError = ValueError  # type: ignore[misc,assignment]
    VerifyMismatchError = ValueError  # type: ignore[misc,assignment]

SESSION_COOKIE_NAME = "dmit_session"
SECRET_MASK = "••••••••"

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


def _as_fernet(master_key: bytes | str) -> Fernet:
    return Fernet(normalize_fernet_key(master_key))


def encrypt_secret(plaintext: str, master_key: bytes | str) -> str:
    """Encrypt a sensitive string using Fernet authenticated encryption."""
    if plaintext == "":
        return ""
    token = _as_fernet(master_key).encrypt(plaintext.encode("utf-8"))
    return token.decode("ascii")


def decrypt_secret(ciphertext: str, master_key: bytes | str) -> str:
    """Decrypt a Fernet-encrypted string back into UTF-8 plaintext."""
    if ciphertext == "":
        return ""
    try:
        raw = _as_fernet(master_key).decrypt(ciphertext.encode("ascii"))
    except InvalidToken as exc:
        raise ValueError("Failed to decrypt secret: invalid token or master key") from exc
    return raw.decode("utf-8")


def mask_secret(value: str | None) -> str:
    """Return a zero-leak mask indicator for sensitive values (AC-14.1)."""
    if not value:
        return ""
    return SECRET_MASK


def mask_email(email: str | None) -> str:
    """Mask an email address for UI display (e.g., al***@example.com)."""
    if not email:
        return ""
    cleaned = email.strip()
    if "@" not in cleaned:
        return SECRET_MASK
    local, domain = cleaned.split("@", 1)
    if len(local) <= 1:
        prefix = local[:1] or "*"
    else:
        prefix = local[:2]
    return f"{prefix}***@{domain}"


def _hash_password_scrypt(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    dk_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt_b64}${dk_b64}"


def _verify_password_scrypt(password: str, encoded: str) -> bool:
    parts = encoded.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = base64.urlsafe_b64decode(parts[4].encode("ascii"))
        expected_dk = base64.urlsafe_b64decode(parts[5].encode("ascii"))
        computed_dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected_dk),
        )
        return hmac.compare_digest(computed_dk, expected_dk)
    except Exception:
        return False


def hash_password(password: str, *, force_scrypt: bool = False) -> str:
    """Hash an admin password with Argon2id (or stdlib scrypt fallback)."""
    if not password:
        raise ValueError("Password must not be empty")
    if _ARGON2_HASHER is not None and not force_scrypt:
        return _ARGON2_HASHER.hash(password)
    return _hash_password_scrypt(password)


def _verify_password_werkzeug_scrypt(password: str, encoded: str) -> bool:
    """Verify Werkzeug 3.x `scrypt:N:r:p$salt$hex_digest` password hashes for seamless legacy migration."""
    try:
        header, salt_str, digest_hex = encoded.split("$", 2)
        _, n_s, r_s, p_s = header.split(":")
        n, r, p = int(n_s), int(r_s), int(p_s)
        expected_dk = bytes.fromhex(digest_hex)
        maxmem = max(64 * 1024 * 1024, n * r * p * 256)
        computed_dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt_str.encode("utf-8"),
            n=n,
            r=r,
            p=p,
            maxmem=maxmem,
            dklen=len(expected_dk),
        )
        return hmac.compare_digest(computed_dk, expected_dk)
    except Exception:
        return False


def verify_password(password: str, password_hash: str | None) -> bool:
    """Verify a password against an Argon2id or scrypt hash."""
    if not password or not password_hash:
        return False
    if password_hash.startswith("$argon2"):
        if _ARGON2_HASHER is None:
            return False
        try:
            return bool(_ARGON2_HASHER.verify(password_hash, password))
        except (VerifyMismatchError, InvalidHashError, VerificationError):
            return False
    if password_hash.startswith("scrypt$"):
        return _verify_password_scrypt(password, password_hash)
    if password_hash.startswith("scrypt:"):
        return _verify_password_werkzeug_scrypt(password, password_hash)
    return False


def _derive_session_key(secret_key: bytes | str) -> bytes:
    key_bytes = (
        secret_key.encode("utf-8") if isinstance(secret_key, str) else bytes(secret_key)
    )
    if not key_bytes:
        raise ValueError("Session signing key cannot be empty")
    return hmac.new(key_bytes, b"dmit-session-cookie-hmac-v1", hashlib.sha256).digest()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def create_session_cookie(
    username: str,
    secret_key: bytes | str,
    *,
    ttl_seconds: int = 7 * 86400,
    now: int | None = None,
) -> str:
    """Create an HMAC-SHA256 signed session cookie token for dmit_session."""
    if not username:
        raise ValueError("username cannot be empty")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    issued_at = int(time.time()) if now is None else int(now)
    payload = {
        "u": username,
        "iat": issued_at,
        "exp": issued_at + int(ttl_seconds),
        "jti": secrets.token_urlsafe(8),
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )
    payload_b64 = _b64url_encode(payload_bytes)
    signing_key = _derive_session_key(secret_key)
    sig = hmac.new(signing_key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_session_cookie(
    cookie_value: str | None,
    secret_key: bytes | str,
    *,
    now: int | None = None,
) -> dict[str, Any] | None:
    """Verify an HMAC-signed dmit_session cookie; returns decoded session dict or None."""
    if not cookie_value or "." not in cookie_value:
        return None
    parts = cookie_value.split(".")
    if len(parts) != 2:
        return None
    payload_b64, sig_b64 = parts
    if not payload_b64 or not sig_b64:
        return None
    try:
        signing_key = _derive_session_key(secret_key)
        expected_sig = _b64url_encode(
            hmac.new(signing_key, payload_b64.encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(expected_sig.encode("ascii"), sig_b64.encode("ascii")):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        username = payload.get("u")
        exp = payload.get("exp")
        iat = payload.get("iat")
        if not isinstance(username, str) or not username or not isinstance(exp, int):
            return None
        current_ts = int(time.time()) if now is None else int(now)
        if current_ts >= exp:
            return None
        return {
            "username": username,
            "iat": int(iat) if isinstance(iat, int) else 0,
            "exp": exp,
        }
    except Exception:
        return None


def session_cookie_options(
    *,
    ttl_seconds: int = 7 * 86400,
    secure: bool = False,
) -> dict[str, Any]:
    """Standard HttpOnly cookie attributes for FastAPI response.set_cookie."""
    return {
        "key": SESSION_COOKIE_NAME,
        "httponly": True,
        "samesite": "lax",
        "max_age": ttl_seconds,
        "path": "/",
        "secure": secure,
    }


def verify_constant_time_token(provided: str | None, expected: str | None) -> bool:
    """Constant-time token comparison rejecting empty/unconfigured secrets."""
    if not provided or not expected:
        return False
    provided_bytes = provided.strip().encode("utf-8")
    expected_bytes = expected.strip().encode("utf-8")
    if not provided_bytes or not expected_bytes:
        return False
    return hmac.compare_digest(provided_bytes, expected_bytes)


def extract_bearer_token(authorization_header: str | None) -> str | None:
    """Extract bearer token from 'Authorization: Bearer <token>' header."""
    if not authorization_header:
        return None
    scheme, _, credentials = authorization_header.strip().partition(" ")
    if scheme.lower() != "bearer" or not credentials.strip():
        return None
    return credentials.strip()


def verify_bearer_token(
    authorization_header: str | None,
    expected_token: str | None,
) -> bool:
    """Constant-time check for Authorization: Bearer <API_TOKEN>."""
    token = extract_bearer_token(authorization_header)
    return verify_constant_time_token(token, expected_token)


def verify_trigger_token(
    x_trigger_token: str | None,
    expected_token: str | None,
) -> bool:
    """Constant-time check for inbound webhook X-Trigger-Token."""
    return verify_constant_time_token(x_trigger_token, expected_token)


class SecretManager:
    """Convenience wrapper binding master key operations to Settings."""

    def __init__(self, master_key: bytes, *, session_ttl_seconds: int = 7 * 86400) -> None:
        self._master_key = normalize_fernet_key(master_key)
        self._session_ttl_seconds = session_ttl_seconds

    @classmethod
    def from_settings(cls, settings: Settings) -> SecretManager:
        return cls(
            settings.ensure_master_key(),
            session_ttl_seconds=settings.SESSION_TTL_SECONDS,
        )

    @property
    def master_key(self) -> bytes:
        return self._master_key

    def encrypt(self, plaintext: str) -> str:
        return encrypt_secret(plaintext, self._master_key)

    def decrypt(self, ciphertext: str) -> str:
        return decrypt_secret(ciphertext, self._master_key)

    def mask(self, value: str | None) -> str:
        return mask_secret(value)

    def create_session(self, username: str, *, ttl_seconds: int | None = None) -> str:
        return create_session_cookie(
            username,
            self._master_key,
            ttl_seconds=ttl_seconds or self._session_ttl_seconds,
        )

    def verify_session(self, cookie_value: str | None) -> dict[str, Any] | None:
        return verify_session_cookie(cookie_value, self._master_key)
