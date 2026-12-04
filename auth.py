"""Password hashing and HMAC-signed session cookie utilities using standard library."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from typing import Optional

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
SESSION_COOKIE_NAME = "wn_session"
SESSION_MAX_AGE_SECONDS = 90 * 24 * 3600


def hash_password(password: str) -> str:
    """Hash a password with random salt using scrypt."""
    if len(password) < 6:
        raise ValueError("密码长度至少需要 6 位")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=64,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored scrypt hash."""
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n_val, r_val, p_val = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False

    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n_val,
        r=r_val,
        p=p_val,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def create_session_token(
    user_id: str,
    secret: str,
    *,
    max_age_seconds: int = SESSION_MAX_AGE_SECONDS,
    now_ts: Optional[int] = None,
) -> str:
    """Create a signed, expiring session token."""
    issued_at = int(now_ts if now_ts is not None else time.time())
    expires_at = issued_at + max_age_seconds
    payload = f"{user_id}.{expires_at}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{payload}.{sig_b64}"


def verify_session_token(
    token: str,
    secret: str,
    *,
    now_ts: Optional[int] = None,
) -> Optional[str]:
    """Verify session token signature and expiry; return user_id if valid."""
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None
    user_id, exp_str, sig_b64 = parts
    if not user_id:
        return None
    try:
        expires_at = int(exp_str)
    except ValueError:
        return None

    current_ts = int(now_ts if now_ts is not None else time.time())
    if current_ts >= expires_at:
        return None

    payload = f"{user_id}.{expires_at}"
    expected_sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
    if not hmac.compare_digest(sig_b64, expected_b64):
        return None
    return user_id
