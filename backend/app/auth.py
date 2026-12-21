"""Anonymous device auth.

Token format (H1, 2026-12-04)::
    base64url(device_id) + "." + nonce + "." + exp + "." + version + "." + sig
where ``exp`` is a unix timestamp 30 days after issue, ``version`` is
the device's ``token_version`` at issue time, and ``sig`` is
``hmac_sha256(secret, device_id + "." + nonce + "." + exp + "." + version)``.

``verify_token`` checks the signature, the expiry, the device's
existence AND that the token's version still matches the stored
``token_version`` — bumping the version (logout, password change /
reset, one-time migration) revokes every token issued before the
bump. Tokens in the old 3-segment format
(``b64.nonce.sig``) fail the 5-segment split and are rejected with
401, so pre-existing tokens die on deploy with no extra work.

The signing secret lives in the settings table (auto-generated on first
boot); a JWT_SECRET env var, when set, overrides it for backwards
compatibility with existing deployments.
"""
import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Depends, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import database
from .errors import ApiError

_bearer = HTTPBearer(auto_error=False)

# Tokens live 30 days from issue; clients must re-authenticate after
# that (anonymous: /auth/device; email accounts: /auth/login-email).
TOKEN_TTL_DAYS = 30


def _secret() -> str:
    return database.get_or_create_jwt_secret()


def _b64e(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def _b64d(s: str) -> str:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def issue_token(device_id: str) -> str:
    device = database.get_device(device_id)
    version = (device or {}).get("token_version") or 0
    nonce = secrets.token_hex(16)
    exp = int(
        (datetime.now(timezone.utc) + timedelta(days=TOKEN_TTL_DAYS)).timestamp()
    )
    payload = f"{device_id}.{nonce}.{exp}.{version}"
    sig = hmac.new(
        _secret().encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    return f"{_b64e(device_id)}.{nonce}.{exp}.{version}.{sig}"


def verify_token(token: str) -> str:
    """Return the device_id if the token is valid, else raise 401.

    Rejects, in order: unparsable tokens (including every old
    3-segment token), bad signatures, expired tokens
    (``token_expired``), unknown devices, and tokens whose version no
    longer matches the device (``token_revoked`` — logout / password
    change / reset bumped the version)."""
    try:
        b64_id, nonce, exp_s, version_s, sig = token.split(".")
        device_id = _b64d(b64_id)
        exp = int(exp_s)
        version = int(version_s)
    except (ValueError, Exception):
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "invalid_token", "invalid token")
    payload = f"{device_id}.{nonce}.{exp}.{version}"
    expected = hmac.new(
        _secret().encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "invalid_token", "invalid token")
    if exp <= int(datetime.now(timezone.utc).timestamp()):
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "token_expired", "token expired")
    device = database.get_device(device_id)
    if device is None:
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "unknown_device", "unknown device")
    if (device.get("token_version") or 0) != version:
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "token_revoked", "token revoked")
    return device_id


def get_current_device(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str:
    if creds is None or creds.scheme.lower() != "bearer":
        raise ApiError(
            status.HTTP_401_UNAUTHORIZED,
            "missing_token",
            "missing bearer token",
        )
    return verify_token(creds.credentials)


def get_optional_device(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str | None:
    """Device id when a valid bearer token is present, else None.
    Invalid tokens also yield None (public resources stay public;
    protected ones check for None themselves)."""
    if creds is None or creds.scheme.lower() != "bearer":
        return None
    try:
        return verify_token(creds.credentials)
    except Exception:
        return None
