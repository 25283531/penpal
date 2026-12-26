"""Web admin console backend (/api/v1/admin/*).

Auth: no env-var password. First-time setup sets a password
(scrypt hash stored in the settings table) but is gated — see
admin_setup below: a one-time setup token from the
PENPAL_ADMIN_SETUP_TOKEN env var, or a genuinely local request
when that env var is unset. Afterwards a login form issues a
random session token stored in the DB and sent as an HttpOnly
cookie. All admin endpoints require a valid session. An
already-initialized deployment (production) is unaffected by
the setup gate: setup can never run again, login is unchanged.

PRIVACY RED LINE: the admin console only ever sees AGGREGATE numbers —
totals, letters per character, per-type violation counts — EXCEPT for
the audited letter-view path below (/letters … /view + /audit-log).
That path is the single exception, and it is gated twice: a view needs
a stated reason AND the admin must present the decryption key for this
one view (paste the .encryption.key contents, or upload the key file).
The presented key is checked against the stored key's SHA256
fingerprint with a constant-time comparison and is then used — not
the stored key file — to decrypt in memory only; it is never logged,
never echoed back, and is dropped as soon as the request ends. A
missing or wrong key is refused and the attempt itself is audited
(result key_missing / key_mismatch). Every view writes one
append-only audit row (time, operator, letter id, reason, result —
never content) before the content is returned. If the audit write
fails, the view is refused. There is no delete endpoint for the audit
log.

NOTE: the server still keeps its key file — reply generation has to
read letters, so it needs the key. What changed is only the *admin
view* path: clicking a letter in /admin no longer decrypts on its
own; the admin must present the key each time.
"""
import hashlib
import hmac
import json
import logging
import math
import re
import os
import secrets
import sqlite3
from typing import Literal

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Request, Response

from .errors import ApiError
from pydantic import BaseModel, Field

from . import crypto, database
from .llm import PROVIDER_NAMES

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

ADMIN_COOKIE = "penpal_admin_session"

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"), salt=salt,
        n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        if len(parts) != 6 or parts[0] != "scrypt":
            return False
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        dk = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32
        )
        return hmac.compare_digest(dk.hex(), parts[5])
    except (ValueError, TypeError):
        return False


def _password_set() -> bool:
    return bool(database.get_setting("admin.password_hash", ""))


def _new_session(response: Response) -> None:
    token, max_age = database.create_admin_session()
    response.set_cookie(
        ADMIN_COOKIE, token, max_age=max_age, httponly=True, samesite="lax", path="/",
    )


def require_admin(request: Request) -> str:
    token = request.cookies.get(ADMIN_COOKIE)
    if not token or not database.admin_session_valid(token):
        raise ApiError(401, "admin_login_required", "admin login required")
    return token


def _is_admin(request: Request) -> bool:
    token = request.cookies.get(ADMIN_COOKIE)
    return bool(token) and database.admin_session_valid(token)


class PasswordIn(BaseModel):
    """Admin LOGIN: keeps the original 6-char minimum. An existing
    (weak) admin password must never be locked out by validation
    (422) — a wrong password is a 401, and the 12-char rule only
    bites when the password is next CHANGED (see change-password)."""
    password: str = Field(..., min_length=6, max_length=128)


class SetupPasswordIn(BaseModel):
    """First-time admin setup: at least 8 chars (H2 — the old 6-char
    minimum was too weak for a fresh password). `setup_token` is
    the one-time PENPAL_ADMIN_SETUP_TOKEN value when the operator
    configured one; it is never logged or echoed back."""
    password: str = Field(..., min_length=8, max_length=128)
    setup_token: str | None = Field(None, max_length=256)


# H2 brute-force lockout (admin login): 3 failures lock the IP for
# 10 minutes; the 4th attempt inside the window gets 429 + Retry-After.
ADMIN_LOCK_MAX_FAILURES = 3
ADMIN_LOCK_SECONDS = 600


def _admin_client_ip(request: Request) -> str:
    if request.client:
        return request.client.host
    return "unknown"


@router.get("/status")
def admin_status(request: Request):
    # Anonymous callers learn only that they are not logged in.
    # password_set used to be returned to anyone, which told a
    # scanner exactly whether first-time setup was still open;
    # the console now defaults to the login form and offers setup
    # as an explicit mode (admin.html), so it needs no such hint.
    if not _is_admin(request):
        return {"authenticated": False}
    return {"authenticated": True, "password_set": _password_set()}


# First-time setup gate (prelaunch B). Before this, whoever reached
# a fresh deployment first could claim the admin password.
# Rules, in order:
# 1. PENPAL_ADMIN_SETUP_TOKEN set in env -> the request must
#    present that exact token (constant-time compare). It is
#    one-time in effect: once a password exists, setup can never
#    run again, so the token is useless afterwards — remove it
#    from env after initialization anyway. A configured token
#    shorter than 16 chars is refused outright (fail closed:
#    a guessable setup token is worse than none).
# 2. Env unset -> only a genuinely local request may set up.
#    "Local" means a loopback client AND no proxy forwarding
#    headers: behind Cloudflare Tunnel / Caddy every remote
#    visitor arrives from 127.0.0.1, but the proxy adds
#    CF-Connecting-IP / X-Forwarded-For, which a direct local
#    request does not carry. Remote setup without a token is
#    refused — the secure default.
# Production is already initialized, so neither rule changes
# anything there: setup stays impossible, login is untouched.
SETUP_TOKEN_ENV = "PENPAL_ADMIN_SETUP_TOKEN"
SETUP_TOKEN_MIN_LENGTH = 16
_FORWARDING_HEADERS = ("cf-connecting-ip", "x-forwarded-for",
                       "x-real-ip", "forwarded")


def _is_local_request(request: Request) -> bool:
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"):
        return False
    return not any(request.headers.get(h) for h in _FORWARDING_HEADERS)


def _setup_authorized(body: SetupPasswordIn, request: Request) -> bool:
    configured = os.environ.get(SETUP_TOKEN_ENV, "")
    if configured:
        if len(configured) < SETUP_TOKEN_MIN_LENGTH:
            logger.warning(
                "%s is set but shorter than %d chars; refusing admin setup",
                SETUP_TOKEN_ENV, SETUP_TOKEN_MIN_LENGTH)
            return False
        presented = body.setup_token or request.headers.get(
            "x-admin-setup-token", "")
        return bool(presented) and hmac.compare_digest(
            presented, configured)
    return _is_local_request(request)


@router.post("/setup")
def admin_setup(body: SetupPasswordIn, response: Response,
                request: Request):
    # Setup-token guessing gets the same lockout as admin login
    # (3 failures -> IP locked 10 minutes), checked before the
    # token is compared.
    ip = _admin_client_ip(request)
    retry_after = database.login_lock_retry_after(
        "admin_setup", ip, "", ADMIN_LOCK_MAX_FAILURES,
        ADMIN_LOCK_SECONDS)
    if retry_after:
        logger.warning(
            "admin setup locked out: ip=%s retry_after=%ss",
            ip, retry_after)
        raise ApiError(
            429, "rate_limited", "设置尝试次数过多，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    # Authorization BEFORE the already-set check: an unauthorized
    # caller gets the same refusal whether or not a password
    # exists, so setup cannot be used as an initialization oracle.
    if not _setup_authorized(body, request):
        database.record_login_failure("admin_setup", ip)
        raise ApiError(
            403, "admin_setup_forbidden",
            "首次设置需要 setup token（服务器环境变量 "
            "PENPAL_ADMIN_SETUP_TOKEN）或在本机访问")
    database.clear_login_failures("admin_setup", ip)
    # Check + write are one BEGIN IMMEDIATE transaction: two
    # concurrent authorized setups cannot both win.
    if not database.try_initialize_admin_password(
            hash_password(body.password)):
        raise ApiError(400, "admin_password_already_set", "admin password already set")
    _new_session(response)
    return {"ok": True}


@router.post("/login")
def admin_login(body: PasswordIn, response: Response, request: Request):
    ip = _admin_client_ip(request)
    # Lock is checked BEFORE the password is verified: a locked IP
    # learns nothing about whether the password was right.
    retry_after = database.login_lock_retry_after(
        "admin", ip, "", ADMIN_LOCK_MAX_FAILURES, ADMIN_LOCK_SECONDS,
    )
    if retry_after:
        # No password (or hash) is ever logged — only the IP and the
        # remaining lock time.
        logger.warning(
            "admin login locked out: ip=%s retry_after=%ss", ip, retry_after,
        )
        raise ApiError(
            429, "rate_limited", "登录尝试次数过多，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    stored = database.get_setting("admin.password_hash", "")
    if not stored or not verify_password(body.password, stored):
        database.record_login_failure("admin", ip)
        raise ApiError(401, "admin_wrong_password", "wrong password")
    database.clear_login_failures("admin", ip)
    _new_session(response)
    return {"ok": True}


@router.post("/logout")
def admin_logout(request: Request, response: Response):
    token = request.cookies.get(ADMIN_COOKIE)
    if token:
        database.delete_admin_session(token)
    response.delete_cookie(ADMIN_COOKIE, path="/")
    return {"ok": True}


class ChangePasswordIn(BaseModel):
    current_password: str = Field(...)
    new_password: str = Field(...)


@router.post("/change-password")
def admin_change_password(body: ChangePasswordIn, request: Request):
    """Change the admin password. The session that makes the change
    stays valid (no re-login needed); every other admin session is
    revoked. Password values are never logged or returned."""
    token = require_admin(request)
    stored = database.get_setting("admin.password_hash", "")
    if not stored or not verify_password(body.current_password, stored):
        raise ApiError(401, "admin_wrong_password", "当前密码错误")
    if len(body.new_password) < 12:
        raise ApiError(400, "admin_password_too_short", "新密码至少 12 位")
    database.set_setting("admin.password_hash", hash_password(body.new_password))
    database.delete_admin_sessions_except(token)
    return {"ok": True}


@router.get("/dashboard")
def admin_dashboard(request: Request):
    require_admin(request)
    return database.dashboard_stats()


@router.get("/wallet")
def admin_wallet(request: Request):
    """Wallet Batch 3 + 1C three-zone read-only report: site
    token alert lines (alert only, never a fuse), provider cost
    + balance runway, counting health with hashed top
    principals. Aggregates only — no device, email, or content."""
    require_admin(request)
    from . import usage_ledger
    return usage_ledger.wallet_report()


@router.get("/scheduler-runs")
def admin_scheduler_runs(request: Request, limit: int = 20):
    """Recent automatic reply-scheduler passes (counts only — no
    device ids, no letter text). Lets an operator see whether due
    replies are being generated, queued for want of an LLM key, or
    failing, without looking at any single user's data."""
    require_admin(request)
    return {
        "summary": database.scheduler_summary(),
        "runs": database.list_scheduler_runs(limit=max(1, min(limit, 100))),
    }


# ---------- audited letter view + audit log ----------

# The only permitted reasons for viewing a letter's content. The
# reason is mandatory: a view without one is refused (400) before any
# decryption happens.
AUDIT_REASONS = ("执法检查", "用户申诉", "故障排查", "其他")


def _operator_label(session_token: str) -> str:
    """Operator label for audit rows: a short digest of the admin
    session token — enough to tell sessions apart, never the token."""
    return "admin:" + hashlib.sha256(session_token.encode("utf-8")).hexdigest()[:12]


class LetterViewIn(BaseModel):
    reason: str = Field(..., min_length=1, max_length=20)
    note: str | None = Field(None, max_length=500)
    # Decryption key presented by the admin for THIS view only (the
    # contents of .encryption.key, pasted or uploaded). Required: the
    # view decrypts with this key, never with the stored key file.
    # Never logged, never echoed back, dropped when the request ends.
    decryption_key: str | None = Field(None, max_length=200)


@router.get("/letters")
def admin_list_letters(
    request: Request, character_id: str | None = None,
    direction: str | None = None, status: str | None = None,
    device_digest: str | None = None, since: str | None = None,
    until: str | None = None, limit: int = 100,
):
    """Metadata-only letter list (person, time, status, device digest).
    Letter content is NEVER included here."""
    require_admin(request)
    if direction is not None and direction not in ("user", "ai"):
        raise ApiError(400, "invalid_direction", "direction must be 'user' or 'ai'")
    return database.list_letter_metadata(
        character_id=character_id, direction=direction, status=status,
        device_digest=device_digest, since=since, until=until, limit=limit,
    )


@router.get("/letters/{letter_id}")
def admin_letter_metadata(letter_id: int, request: Request):
    """Metadata for one letter (no content)."""
    require_admin(request)
    raw = database.get_letter_raw(letter_id)
    if raw is None:
        raise ApiError(404, "letter_not_found", "letter not found")
    return {k: v for k, v in raw.items() if k != "text_encrypted"}


@router.post("/letters/{letter_id}/view")
def admin_view_letter(letter_id: int, body: LetterViewIn, request: Request):
    """Decrypt and show one letter's content — audited, always.

    The admin must present the decryption key for this one view
    (decryption_key = the contents of .encryption.key). The presented
    key is checked against the stored key's SHA256 fingerprint with a
    constant-time comparison; only then is it used to decrypt, in
    memory only. The key value is never logged or echoed back, and is
    dropped when the request ends. The server still keeps its key
    file — reply generation needs it — this gate applies to the admin
    view path only.

    Order of operations (deliberate):
    1. reason is validated first (missing/invalid reason -> 400, no
       decryption, no audit row for a view that never happened);
    2. reason "其他" with an empty note -> 400, likewise no audit
       row, no decryption;
    3. the letter must exist (missing -> 404, audited not_found);
    4. the presented key must be present and match the stored key's
       fingerprint (missing -> 400 key_missing, mismatch -> 403
       key_mismatch; both audited, no content returned);
    5. the letter is decrypted in memory with the PRESENTED key;
    6. the audit row is written BEFORE any content is returned — if
       the audit write fails, the view is refused (503) and no content
       is returned;
    7. a decrypt failure is itself audited (result=decrypt_failed)
       and returns an error, never partial content.
    """
    token = require_admin(request)
    operator = _operator_label(token)
    reason = (body.reason or "").strip()
    if reason not in AUDIT_REASONS:
        raise ApiError(
            400, "audit_reason_required",
            "查看信件必须填写查看原因（执法检查 / 用户申诉 / 故障排查 / 其他）",
        )
    note = (body.note or "").strip() or None
    if reason == "其他" and not note:
        raise ApiError(
            400, "audit_note_required_for_other",
            "查看原因选“其他”时必须填写备注",
        )
    raw = database.get_letter_raw(letter_id)
    if raw is None:
        try:
            database.record_audit_log(
                operator, "letter_view_failed", letter_id, reason, "not_found", note,
            )
        except Exception:
            pass  # a missing letter is a 404 either way
        raise ApiError(404, "letter_not_found", "letter not found")
    presented = (body.decryption_key or "").strip()
    if not presented:
        _audit_key_failure(operator, letter_id, reason, note, "key_missing")
        raise ApiError(
            400, "decryption_key_required",
            "查看信件必须当场出示解密密钥（粘贴 .encryption.key 里的内容，或上传密钥文件）；不出示无法解密查看",
        )
    if not crypto.presented_key_matches(presented):
        _audit_key_failure(operator, letter_id, reason, note, "key_mismatch")
        presented = ""
        raise ApiError(
            403, "decryption_key_mismatch",
            "出示的解密密钥与服务器密钥不符，本次查看已被拒绝并记入审计日志",
        )
    try:
        text = crypto.decrypt_text_with_key(raw["text_encrypted"], presented)
        result = "ok"
    except (InvalidToken, ValueError):
        text = None
        result = "decrypt_failed"
    finally:
        # Drop the presented key from this request's memory as soon as
        # decryption is done; it must not linger in the request body.
        presented = ""
        body.decryption_key = None
    try:
        audit = database.record_audit_log(
            operator,
            "letter_view" if result == "ok" else "letter_view_failed",
            letter_id, reason, result, note,
        )
    except Exception as e:
        raise ApiError(
            503, "audit_log_failed",
            "审计日志写入失败，本次查看已被拒绝",
        ) from e
    if text is None:
        raise ApiError(
            502, "letter_decrypt_failed",
            "信件解密失败（密钥可能已更换或数据损坏），本次查看已记入审计日志",
        )
    meta = {k: v for k, v in raw.items() if k != "text_encrypted"}
    return {**meta, "text": text, "audit_id": audit["id"]}


def _audit_key_failure(operator: str, letter_id: int, reason: str,
                       note: str | None, result: str) -> None:
    """Best-effort audit row for a refused key attempt (key_missing /
    key_mismatch). The row carries no letter content and no key
    material — only the result. A failed audit write must not change
    the refusal itself, so failures are swallowed here."""
    try:
        database.record_audit_log(
            operator, "letter_view_failed", letter_id, reason, result, note,
        )
    except Exception:
        pass


@router.get("/audit-log")
def admin_audit_log(
    request: Request, letter_id: int | None = None,
    since: str | None = None, until: str | None = None, limit: int = 100,
):
    """Append-only audit log (time, operator, action, letter id,
    reason, result). Audit rows never contain letter content, and
    there is intentionally NO delete endpoint for this log."""
    require_admin(request)
    return database.list_audit_logs(
        letter_id=letter_id, since=since, until=until, limit=limit,
    )


@router.get("/key-status")
def admin_key_status(request: Request):
    """Decryption-key status: whether the key file exists, its path and
    its SHA256 fingerprint (first 12 hex chars). The key value itself
    is never returned. Deployment: DATA_DIR=/app/data, so the file is
    /app/data/.encryption.key inside the container's data volume —
    back it up separately from the database; losing it makes all
    encrypted letters permanently unrecoverable."""
    require_admin(request)
    return crypto.key_status()


SETTABLE_KEYS = set(database.DEFAULT_SETTINGS) - {"admin.password_hash", "auth.jwt_secret"}


def _masked_settings() -> dict[str, str]:
    all_settings = database.get_all_settings()
    out: dict[str, str] = {}
    for key in sorted(SETTABLE_KEYS):
        val = all_settings.get(key, "")
        if key in database.SECRET_SETTINGS:
            out[key] = database.SETTING_MASK if val else ""
        else:
            out[key] = val
    return out


def _validate_provider_balances(raw) -> str:
    """Normalize admin-maintained provider balances (Batch 3):
    {"provider": {"balance": n, "currency": "CNY", "low": n}}.
    Accepts the dict or its JSON string; anything malformed is a
    400, never silently stored (a bad balance would corrupt the
    runway estimate the alerting depends on)."""
    if raw is None or raw == "":
        return ""
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            raise ApiError(400, "invalid_provider_balances",
                           "provider balances must be JSON")
    if not isinstance(data, dict):
        raise ApiError(400, "invalid_provider_balances",
                       "provider balances must be an object")
    out = {}
    for provider, entry in data.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}",
                            str(provider)):
            raise ApiError(400, "invalid_provider_balances",
                           f"bad provider name: {provider!r}")
        if not isinstance(entry, dict):
            raise ApiError(400, "invalid_provider_balances",
                           f"balance entry for {provider} must be "
                           "an object")
        try:
            balance = float(entry["balance"])
            low = float(entry.get("low") or 0)
        except (KeyError, TypeError, ValueError):
            raise ApiError(400, "invalid_provider_balances",
                           f"balance for {provider} must be a "
                           "number")
        if isinstance(entry.get("balance"), bool) or \
                isinstance(entry.get("low"), bool) or \
                not math.isfinite(balance) or balance < 0 or \
                not math.isfinite(low) or low < 0:
            raise ApiError(400, "invalid_provider_balances",
                           f"balance/low for {provider} must be "
                           "finite and >= 0")
        currency = str(entry.get("currency") or "").strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", currency):
            raise ApiError(400, "invalid_provider_balances",
                           f"currency for {provider} must be a "
                           "3-letter code")
        out[str(provider)] = {"balance": balance, "low": low,
                              "currency": currency}
    return json.dumps(out, ensure_ascii=False) if out else ""


def _validate_settings(values: dict) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, raw in values.items():
        if key not in SETTABLE_KEYS:
            raise ApiError(400, "unknown_setting", f"unknown setting: {key}")
        if key in database.SECRET_SETTINGS:
            if raw is None:
                continue
            val = str(raw)
            if val == database.SETTING_MASK:
                continue
            cleaned[key] = val.strip()
            continue
        if key == "llm.models_json":
            from . import model_registry
            try:
                entries = model_registry.validate_entries(raw)
            except model_registry.RegistryError as e:
                raise ApiError(400, "invalid_models_json", str(e))
            cleaned[key] = (json.dumps(entries, ensure_ascii=False)
                            if entries else "")
        elif key in ("generation.entry", "review.entry",
                     "embedding.entry", "rerank.entry",
                     "crisis_judge1.entry", "crisis_judge2.entry"):
            cleaned[key] = str(raw).strip() if raw is not None else ""
        elif key == "llm.idle_batch_limit":
            try:
                n = int(raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_idle_batch_limit",
                               "idle batch limit must be an integer")
            if not 1 <= n <= 500:
                raise ApiError(400, "invalid_idle_batch_limit",
                               "idle batch limit must be 1-500")
            cleaned[key] = str(n)
        elif key == "embedding.provider":
            val = str(raw).strip() if raw is not None else ""
            if val and val not in ("siliconflow", "deepinfra", "qwen"):
                raise ApiError(
                    400, "unknown_embedding_provider",
                    "embedding provider must be siliconflow, "
                    "deepinfra or qwen "
                    "(only verified embedding endpoints)")
            cleaned[key] = val
        elif key == "embedding.timeout_seconds":
            try:
                n = int(raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_embedding_timeout",
                               "embedding timeout must be an integer")
            if not 1 <= n <= 30:
                raise ApiError(400, "invalid_embedding_timeout",
                               "embedding timeout must be 1-30 seconds")
            cleaned[key] = str(n)
        elif key in ("crisis.judge1.provider",
                     "crisis.judge2.provider"):
            val = str(raw).strip() if raw is not None else ""
            if val and val not in PROVIDER_NAMES:
                raise ApiError(400, "unknown_llm_provider",
                               f"unknown crisis judge provider: {val}")
            cleaned[key] = val
        elif key == "crisis.intent_timeout_seconds":
            try:
                n = int(raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_crisis_intent_timeout",
                               "crisis intent timeout must be an integer")
            if not 1 <= n <= 5:
                raise ApiError(400, "invalid_crisis_intent_timeout",
                               "crisis intent timeout must be 1-5 seconds")
            cleaned[key] = str(n)
        elif key == "review.provider":
            val = str(raw).strip() if raw is not None else ""
            if val and val not in PROVIDER_NAMES:
                raise ApiError(400, "unknown_llm_provider",
                               f"unknown review provider: {val}")
            cleaned[key] = val
        elif key == "review.timeout_seconds":
            try:
                n = int(raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_review_timeout",
                               "review timeout must be an integer")
            if not 2 <= n <= 30:
                raise ApiError(400, "invalid_review_timeout",
                               "review timeout must be 2-30 seconds")
            cleaned[key] = str(n)
        elif key == "llm.default_provider":
            val = str(raw).strip()
            if val not in PROVIDER_NAMES:
                raise ApiError(400, "unknown_llm_provider", f"unknown LLM provider: {val}")
            cleaned[key] = val
        elif key == "wallet.enabled":
            if raw in (True, 1, "1", "true", "on"):
                cleaned[key] = "1"
            elif raw in (False, 0, "0", "false", "off"):
                cleaned[key] = "0"
            else:
                raise ApiError(400, "invalid_wallet_enabled",
                               "wallet.enabled must be boolean")
        elif key in ("memory.evolution_enabled",
                     "memory.reflection_enabled") or key.endswith(".enabled"):
            cleaned[key] = "1" if raw in (True, 1, "1", "true", "on") else "0"
        elif key == "memory.consolidation_interval_days":
            try:
                n = int(raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_consolidation_interval", "consolidation interval must be an integer")
            if not 1 <= n <= 7:
                raise ApiError(400, "invalid_consolidation_interval", "consolidation interval must be 1-7 days")
            cleaned[key] = str(n)
        elif key in ("memory.cadence_quiet_days",
                     "memory.cadence_dormant_days"):
            try:
                n = int(raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_cadence_days",
                               "cadence thresholds must be integers")
            if not 1 <= n <= 730:
                raise ApiError(400, "invalid_cadence_days",
                               "cadence thresholds must be 1-730 days")
            cleaned[key] = str(n)
        elif key in ("wallet.tier_consolidation",
                     "wallet.tier_embedding",
                     "wallet.tier_failover", "wallet.daily_cap"):
            try:
                n = int(raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_wallet_cap",
                               "wallet cap must be an integer")
            if not 1000 <= n <= 100_000_000:
                raise ApiError(400, "invalid_wallet_cap",
                               "wallet cap must be 1000-100000000")
            cleaned[key] = str(n)
        elif key in ("wallet.site_warn_tokens",
                     "wallet.site_emergency_tokens"):
            # Batch 3 alert lines only — crossing them gates
            # nothing; still validate so a typo cannot silence
            # or invert the alerting.
            try:
                n = int(raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_wallet_site_line",
                               "wallet site line must be an integer")
            if not 1000 <= n <= 1_000_000_000_000:
                raise ApiError(400, "invalid_wallet_site_line",
                               "wallet site line must be "
                               "1000-1000000000000")
            cleaned[key] = str(n)
        elif key == "wallet.provider_balances_json":
            cleaned[key] = _validate_provider_balances(raw)
        elif key == "smtp.port":
            try:
                n = int(raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_smtp_port", "SMTP port must be an integer")
            if not 1 <= n <= 65535:
                raise ApiError(400, "invalid_smtp_port", "SMTP port must be 1-65535")
            cleaned[key] = str(n)
        elif key == "smtp.from":
            val = str(raw).strip() if raw is not None else ""
            if val and ("@" not in val or "\r" in val or "\n" in val):
                raise ApiError(400, "invalid_smtp_from",
                               "sender address must contain @ and no line breaks")
            cleaned[key] = val
        elif key == "smtp.ssl":
            cleaned[key] = "1" if raw in (True, 1, "1", "true", "on") else "0"
        else:
            cleaned[key] = str(raw).strip() if raw is not None else ""
    if ("wallet.site_warn_tokens" in cleaned
            or "wallet.site_emergency_tokens" in cleaned):
        warn = int(cleaned.get(
            "wallet.site_warn_tokens",
            database.get_setting("wallet.site_warn_tokens",
                                 "2000000")))
        emergency = int(cleaned.get(
            "wallet.site_emergency_tokens",
            database.get_setting("wallet.site_emergency_tokens",
                                 "5000000")))
        if warn >= emergency:
            raise ApiError(
                400, "invalid_wallet_site_line",
                "wallet site warn line must be below emergency line")
    # Cross-validate role -> entry references against the
    # EFFECTIVE registry after this save (payload models_json if
    # present, else stored; legacy synthesised entries when the
    # registry is empty). Deleting/renaming an entry that a role
    # still points at, or pointing a role at a missing/wrong-kind
    # entry, is rejected at save time instead of failing closed
    # at runtime.
    # Cadence thresholds must stay ordered (quiet < dormant)
    # against the effective pair after this save.
    if ("memory.cadence_quiet_days" in cleaned
            or "memory.cadence_dormant_days" in cleaned):
        quiet = int(cleaned.get(
            "memory.cadence_quiet_days",
            database.get_setting("memory.cadence_quiet_days", "30")))
        dormant = int(cleaned.get(
            "memory.cadence_dormant_days",
            database.get_setting("memory.cadence_dormant_days", "90")))
        if quiet >= dormant:
            raise ApiError(
                400, "invalid_cadence_days",
                "cadence quiet days must be less than dormant days")
    role_keys = ("generation.entry", "review.entry",
                 "embedding.entry", "rerank.entry",
                 "crisis_judge1.entry", "crisis_judge2.entry")
    if "llm.models_json" in cleaned or any(
            k in cleaned for k in role_keys):
        from . import model_registry
        if "llm.models_json" in cleaned:
            entries = model_registry.validate_entries(
                cleaned["llm.models_json"])
            if not entries:
                entries = []  # explicit clear: legacy view returns
                # only after save; references must be cleared too
        else:
            try:
                entries = model_registry.list_entries()
            except model_registry.RegistryError as e:
                raise ApiError(400, "invalid_models_json", str(e))
        by_id = {e["id"]: e for e in entries}
        for role_key in role_keys:
            role = role_key.split(".")[0]
            entry_id = cleaned.get(
                role_key,
                database.get_setting(role_key, "") or "").strip()
            if not entry_id:
                continue
            entry = by_id.get(entry_id)
            if entry is None:
                raise ApiError(
                    400, "invalid_role_entry",
                    f"{role_key} {entry_id!r} not found in "
                    "llm.models_json; clear the assignment or "
                    "keep the entry")
            if entry["kind"] != model_registry.ROLE_KIND[role]:
                raise ApiError(
                    400, "invalid_role_entry",
                    f"{role_key} {entry_id!r} is kind "
                    f"{entry['kind']!r}, need "
                    f"{model_registry.ROLE_KIND[role]!r}")
    return cleaned


class SettingsIn(BaseModel):
    settings: dict = Field(default_factory=dict)


@router.get("/settings")
def get_settings(request: Request):
    require_admin(request)
    return _masked_settings()


@router.post("/settings")
def set_settings(body: SettingsIn, request: Request):
    require_admin(request)
    cleaned = _validate_settings(body.settings)
    if cleaned:
        database.set_settings(cleaned)
    return _masked_settings()


class MessageIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    body: str = Field(..., min_length=1, max_length=2000)
    audience: str = "all"
    active: bool = True


@router.get("/messages")
def admin_list_messages(request: Request):
    require_admin(request)
    return database.list_messages(include_inactive=True)


@router.post("/messages", status_code=201)
def admin_create_message(body: MessageIn, request: Request):
    require_admin(request)
    return database.create_message(body.title.strip(), body.body.strip(), body.audience.strip() or "all")


@router.put("/messages/{msg_id}")
def admin_update_message(msg_id: str, body: MessageIn, request: Request):
    require_admin(request)
    updated = database.update_message(
        msg_id,
        {"title": body.title.strip(), "body": body.body.strip(),
         "audience": body.audience.strip() or "all", "active": 1 if body.active else 0},
    )
    if not updated:
        raise ApiError(404, "message_not_found", "message not found")
    return updated


@router.delete("/messages/{msg_id}")
def admin_delete_message(msg_id: str, request: Request):
    require_admin(request)
    if not database.delete_message(msg_id):
        raise ApiError(404, "message_not_found", "message not found")
    return {"ok": True}


class ActivityIn(BaseModel):
    id: str | None = None
    title: str = Field(..., min_length=1, max_length=200)
    body: str = Field(..., min_length=1, max_length=2000)
    image_url: str | None = None
    start_at: str | None = None
    end_at: str | None = None
    active: bool = True


@router.get("/activities")
def admin_list_activities(request: Request):
    require_admin(request)
    return database.list_activities(include_inactive=True)


@router.post("/activities", status_code=201)
def admin_create_activity(body: ActivityIn, request: Request):
    require_admin(request)
    return database.create_activity(
        {
            "id": (body.id or "").strip() or None,
            "title": body.title.strip(),
            "body": body.body.strip(),
            "image_url": (body.image_url or "").strip() or None,
            "start_at": (body.start_at or "").strip() or None,
            "end_at": (body.end_at or "").strip() or None,
            "active": body.active,
        }
    )


@router.put("/activities/{act_id}")
def admin_update_activity(act_id: str, body: ActivityIn, request: Request):
    require_admin(request)
    updated = database.update_activity(
        act_id,
        {
            "title": body.title.strip(),
            "body": body.body.strip(),
            "image_url": (body.image_url or "").strip() or None,
            "start_at": (body.start_at or "").strip() or None,
            "end_at": (body.end_at or "").strip() or None,
            "active": 1 if body.active else 0,
        },
    )
    if not updated:
        raise ApiError(404, "activity_not_found", "activity not found")
    return updated


@router.delete("/activities/{act_id}")
def admin_delete_activity(act_id: str, request: Request):
    require_admin(request)
    if not database.delete_activity(act_id):
        raise ApiError(404, "activity_not_found", "activity not found")
    return {"ok": True}


# ---------- subscription aggregates + store-billing config status ----------
#
# PRIVACY: aggregate counts ONLY. No device ids, no emails, no letter
# content ever leave these endpoints. The subscriptions table is built
# by the billing workstream; until it exists (or if its shape differs)
# the aggregate endpoint returns an empty aggregate instead of erroring,
# so the admin console works before/after that migration lands.

_EMPTY_SUBSCRIPTION_AGGREGATE = {
    "available": False,
    "total_subscriptions": 0,
    "total_devices": 0,
    "by_tier": [],
    "by_platform": [],
    "by_status": [],
    "by_product": [],
    "auto_renew": {"on": 0, "off": 0, "unknown": 0},
    "expiring_7d": 0,
    "expiring_30d": 0,
    "expired": 0,
}


def _group_counts(conn, column: str, distinct_devices: bool) -> list[dict]:
    """COUNT per value of one subscriptions column. `column` is only
    ever called with literals from this module, never user input."""
    count_expr = "COUNT(DISTINCT device_id)" if distinct_devices else "COUNT(*)"
    rows = conn.execute(
        f"SELECT COALESCE(NULLIF(TRIM(CAST({column} AS TEXT)), ''), '(未标注)')"
        f" AS name, {count_expr} AS count FROM subscriptions"
        f" GROUP BY name ORDER BY count DESC, name"
    ).fetchall()
    return [{"name": r["name"], "count": r["count"]} for r in rows]


def _subscriptions_aggregate() -> dict:
    try:
        with database.connect() as conn:
            table = conn.execute(
                "SELECT name FROM sqlite_master"
                " WHERE type = 'table' AND name = 'subscriptions'"
            ).fetchone()
            if table is None:
                return dict(_EMPTY_SUBSCRIPTION_AGGREGATE)
            columns = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(subscriptions)").fetchall()
            }
            has_device = "device_id" in columns
            out = dict(_EMPTY_SUBSCRIPTION_AGGREGATE)
            out["available"] = True
            out["total_subscriptions"] = conn.execute(
                "SELECT COUNT(*) FROM subscriptions"
            ).fetchone()[0]
            out["total_devices"] = (
                conn.execute(
                    "SELECT COUNT(DISTINCT device_id) FROM subscriptions"
                ).fetchone()[0]
                if has_device
                else out["total_subscriptions"]
            )
            for key, column in (
                ("by_tier", "tier"),
                ("by_platform", "platform"),
                ("by_status", "status"),
                ("by_product", "product_id"),
            ):
                if column in columns:
                    # Tier/platform headline numbers are people (distinct
                    # devices); status/product are subscription rows.
                    out[key] = _group_counts(
                        conn, column,
                        distinct_devices=has_device and key in ("by_tier", "by_platform"),
                    )
            if "auto_renew" in columns:
                row = conn.execute(
                    "SELECT"
                    " SUM(CASE WHEN auto_renew IN (1, '1', 'true', 'TRUE', 'on')"
                    "      THEN 1 ELSE 0 END) AS on_count,"
                    " SUM(CASE WHEN auto_renew IN (0, '0', 'false', 'FALSE', 'off')"
                    "      THEN 1 ELSE 0 END) AS off_count,"
                    " COUNT(*) AS total FROM subscriptions"
                ).fetchone()
                on_count, off_count = row["on_count"] or 0, row["off_count"] or 0
                out["auto_renew"] = {
                    "on": on_count,
                    "off": off_count,
                    "unknown": (row["total"] or 0) - on_count - off_count,
                }
            if "expires_at" in columns:
                # date() parses ISO timestamps; unparseable/NULL values
                # simply fall out of every bucket. Already-ended
                # statuses are excluded from "expiring soon".
                live = (
                    " AND (status IS NULL OR LOWER(CAST(status AS TEXT)) NOT IN"
                    " ('expired', 'canceled', 'cancelled', 'revoked', 'refunded'))"
                    if "status" in columns else ""
                )
                for key, days in (("expiring_7d", 7), ("expiring_30d", 30)):
                    out[key] = conn.execute(
                        "SELECT COUNT(*) FROM subscriptions"
                        " WHERE date(expires_at) IS NOT NULL"
                        " AND date(expires_at) >= date('now')"
                        f" AND date(expires_at) <= date('now', '+{days} days')"
                        + live
                    ).fetchone()[0]
                out["expired"] = conn.execute(
                    "SELECT COUNT(*) FROM subscriptions"
                    " WHERE date(expires_at) IS NOT NULL"
                    " AND date(expires_at) < date('now')"
                ).fetchone()[0]
            return out
    except sqlite3.Error:
        # A half-migrated/odd-shaped table must not take the console
        # down; report the empty aggregate (available=False).
        logger.warning("subscriptions aggregate unavailable", exc_info=True)
        return dict(_EMPTY_SUBSCRIPTION_AGGREGATE)


@router.get("/subscriptions")
def admin_subscriptions(request: Request):
    """Subscription aggregates only: distinct devices per tier/platform,
    rows per status/product, auto-renew split, expiring-in-7/30-days
    and expired counts. Never device ids, emails or letter content.
    Returns an empty aggregate (available=false) while the
    subscriptions table does not exist yet."""
    require_admin(request)
    return _subscriptions_aggregate()


# Env vars the store-billing integration may read. Only presence is
# reported (configured / not configured) — values are never returned,
# logged or masked-echoed. Several spellings are probed because the
# billing workstream owns the final names; whichever it settles on,
# the console lights up without a code change here. Settings-table
# keys mentioning the stores are probed the same way.
_STORE_ENV_VARS = {
    "google": (
        "GOOGLE_PLAY_PACKAGE_NAME",
        "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON",
        "GOOGLE_PLAY_SERVICE_ACCOUNT_PATH",
        "GOOGLE_PLAY_CREDENTIALS",
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "PLAY_SERVICE_ACCOUNT_JSON",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_PLAY_RTDN_TOPIC",
        "GOOGLE_PLAY_PUBSUB_TOPIC",
    ),
    "apple": (
        "APPLE_BUNDLE_ID",
        "APPLE_ISSUER_ID",
        "APPLE_KEY_ID",
        "APPLE_PRIVATE_KEY",
        "APPLE_IAP_PRIVATE_KEY",
        "APP_STORE_CONNECT_KEY_ID",
        "APP_STORE_CONNECT_ISSUER_ID",
        "APP_STORE_CONNECT_PRIVATE_KEY",
        "APPLE_SHARED_SECRET",
        "APP_STORE_SHARED_SECRET",
        "APPLE_ENVIRONMENT",
    ),
}
_STORE_SETTING_HINTS = {
    "google": ("google", "play"),
    "apple": ("apple", "app_store", "appstore"),
}


def _store_config_status() -> dict:
    settings = database.get_all_settings()
    out: dict[str, dict] = {}
    for store, env_names in _STORE_ENV_VARS.items():
        items = [
            {"name": name, "source": "env",
             "configured": bool(os.environ.get(name, "").strip())}
            for name in env_names
        ]
        hints = _STORE_SETTING_HINTS[store]
        for key in sorted(settings):
            if any(hint in key.lower() for hint in hints):
                value = settings.get(key, "")
                items.append({
                    "name": key, "source": "settings",
                    "configured": bool(value and value != database.SETTING_MASK),
                })
        out[store] = {
            "configured": any(item["configured"] for item in items),
            "items": items,
        }
    return out


@router.get("/billing-config")
def admin_billing_config(request: Request):
    """Store-billing configuration status: for Google Play / Apple,
    which env vars (or settings keys) are present. Booleans only —
    secret values are never returned."""
    require_admin(request)
    return _store_config_status()


class InteractionPersonalityIn(BaseModel):
    text: str = Field(default="", max_length=500)


@router.get("/characters")
def admin_characters(request: Request):
    """Character interaction constraints for viewing/editing.
    Character definitions only — no user data."""
    require_admin(request)
    return [
        {"id": c["id"], "name": c["name"], "name_en": c.get("name_en"),
         "occupation": c.get("occupation"),
         "occupation_en": c.get("occupation_en"),
         "city": c.get("city"), "motto": c.get("motto"),
         "listing_status": c.get("listing_status") or "ready",
         "photo_status": c.get("photo_status"),
         "interaction_personality": c.get("interaction_personality") or ""}
        for c in database.list_characters(include_draft=True)
    ]


@router.put("/characters/{character_id}/interaction-personality")
def admin_update_interaction_personality(
        character_id: str, body: InteractionPersonalityIn, request: Request):
    """Edit a character's long-term interaction constraint. Empty text
    clears the override and the seed value applies again."""
    require_admin(request)
    updated = database.update_character_interaction_personality(
        character_id, body.text)
    if updated is None:
        raise ApiError(404, "not_found", "character not found")
    return {"id": updated["id"], "name": updated["name"],
            "interaction_personality":
                updated.get("interaction_personality") or ""}



class CharacterIn(BaseModel):
    id: str = Field(..., max_length=8)
    name: str = Field(..., max_length=80)
    name_en: str | None = Field(default=None, max_length=80)
    age: int | None = Field(default=None, ge=18, le=120)
    gender: str = Field(..., max_length=20)
    occupation: str = Field(..., max_length=200)
    occupation_en: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, max_length=200)
    city_en: str | None = Field(default=None, max_length=200)
    motto: str | None = Field(default=None, max_length=500)
    motto_en: str | None = Field(default=None, max_length=500)
    personality: str = Field(..., max_length=4000)
    personality_en: str | None = Field(default=None, max_length=4000)
    writing_style: str = Field(..., max_length=4000)
    writing_style_en: str | None = Field(default=None, max_length=4000)
    interaction_personality: str | None = Field(default=None, max_length=500)
    boundaries: str = Field(..., max_length=4000)
    boundaries_en: str | None = Field(default=None, max_length=4000)
    life_history: str = Field(..., max_length=20000)
    life_history_en: str | None = Field(default=None, max_length=20000)
    hobbies: list[str] = Field(default_factory=list, max_length=20)
    topics: list[str] = Field(default_factory=list, max_length=20)
    photo_url: str | None = Field(default=None, max_length=500)
    photo_status: str = Field(default="pending", max_length=20)
    listing_status: str = Field(default="draft", max_length=20)


class CharacterUpdateIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    name_en: str | None = Field(default=None, max_length=80)
    age: int | None = Field(default=None, ge=18, le=120)
    gender: str | None = Field(default=None, max_length=20)
    occupation: str | None = Field(default=None, max_length=200)
    occupation_en: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, max_length=200)
    city_en: str | None = Field(default=None, max_length=200)
    motto: str | None = Field(default=None, max_length=500)
    motto_en: str | None = Field(default=None, max_length=500)
    personality: str | None = Field(default=None, max_length=4000)
    personality_en: str | None = Field(default=None, max_length=4000)
    writing_style: str | None = Field(default=None, max_length=4000)
    writing_style_en: str | None = Field(default=None, max_length=4000)
    interaction_personality: str | None = Field(default=None, max_length=500)
    boundaries: str | None = Field(default=None, max_length=4000)
    boundaries_en: str | None = Field(default=None, max_length=4000)
    life_history: str | None = Field(default=None, max_length=20000)
    life_history_en: str | None = Field(default=None, max_length=20000)
    photo_url: str | None = Field(default=None, max_length=500)
    photo_status: str | None = Field(default=None, max_length=20)
    listing_status: str | None = Field(default=None, max_length=20)


def _admin_character(c: dict) -> dict:
    return {
        "id": c["id"], "name": c["name"], "name_en": c.get("name_en"),
        "age": c.get("age"), "gender": c.get("gender"),
        "occupation": c.get("occupation"),
        "occupation_en": c.get("occupation_en"),
        "city": c.get("city"), "city_en": c.get("city_en"),
        "motto": c.get("motto"), "motto_en": c.get("motto_en"),
        "listing_status": c.get("listing_status") or "ready",
        "photo_status": c.get("photo_status"),
        "photo_url": c.get("photo_url"),
        "interaction_personality": c.get("interaction_personality") or "",
    }


@router.post("/characters", status_code=201)
def admin_create_character(body: CharacterIn, request: Request):
    """人物库 entry: create a pen pal (draft by default). It stays
    invisible to users until listing_status=ready, and an issue can
    only publish with ready characters whose bilingual fields and
    photo_status pass validation."""
    require_admin(request)
    try:
        created = database.create_character(body.model_dump())
    except database.IssueValidationError as e:
        raise ApiError(400, "issue_invalid", "; ".join(e.problems))
    return _admin_character(created)


@router.get("/characters/import-format")
def admin_character_import_format(request: Request):
    """Zip import format spec for monthly pen pals."""
    require_admin(request)
    from .character_import import FORMAT_SPEC
    return FORMAT_SPEC


@router.post("/characters/import-zip", status_code=201)
async def admin_import_character_zip(request: Request):
    """Upload one character zip (raw body, application/zip):
    profile.json + avatar.jpg (+ life1/life2/work.jpg). Creates a
    draft; photos land in DATA_DIR/photos/<id>/."""
    require_admin(request)
    from .character_import import (
        MAX_ZIP_BYTES, CharacterImportError, import_character_zip)
    # Streaming cap (middleware exempts this route from the 64KB
    # body limit): stop reading as soon as 20MB is exceeded rather
    # than buffering an unbounded upload.
    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_ZIP_BYTES:
            raise ApiError(413, "request_too_large",
                           "character zip exceeds 20MB")
        chunks.append(chunk)
    data = b"".join(chunks)
    try:
        result = import_character_zip(data)
    except CharacterImportError as e:
        raise ApiError(400, "character_import_invalid",
                       "; ".join(e.problems))
    except database.IssueValidationError as e:
        raise ApiError(400, "character_import_invalid",
                       "; ".join(e.problems))
    return {"character": _admin_character(result["character"]),
            "photos": result["photos"], "warnings": result["warnings"]}


@router.put("/characters/{character_id}")
def admin_update_character(character_id: str, body: CharacterUpdateIn,
                           request: Request):
    require_admin(request)
    try:
        updated = database.update_character_fields(
            character_id, body.model_dump(exclude_none=True))
    except database.IssueValidationError as e:
        raise ApiError(400, "issue_invalid", "; ".join(e.problems))
    if updated is None:
        raise ApiError(404, "not_found", "character not found")
    return _admin_character(updated)


class IssueIn(BaseModel):
    issue_key: str = Field(..., max_length=7)
    title: str = Field(..., max_length=120)
    starts_at: str = Field(..., max_length=40)
    ends_at: str = Field(..., max_length=40)
    character_ids: list[str] = Field(default_factory=list, max_length=40)
    new_character_ids: list[str] = Field(default_factory=list, max_length=40)
    carryover_character_ids: list[str] = Field(default_factory=list, max_length=40)


class IssueUpdateIn(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    character_ids: list[str] | None = Field(default=None, max_length=40)
    new_character_ids: list[str] | None = Field(default=None, max_length=40)
    carryover_character_ids: list[str] | None = Field(default=None, max_length=40)


def _admin_issue(issue: dict) -> dict:
    return {**issue, "phase": database.issue_phase(issue)}


@router.get("/issues")
def admin_list_issues(request: Request):
    require_admin(request)
    return [_admin_issue(i) for i in database.list_issues()]


@router.get("/issues/eligibility")
def admin_issue_eligibility(request: Request, issue_key: str = ""):
    """Roster picker: carry-over / re-feature / new / blocked with
    republish-gap and year-cap reasons for the target month."""
    require_admin(request)
    return database.issue_eligibility(issue_key)


@router.post("/issues", status_code=201)
def admin_create_issue(body: IssueIn, request: Request):
    """Create a draft monthly issue. Shape is checked now (month
    window in Asia/Shanghai, known characters); the full publish
    checklist (10-12 pen pals, Ari resident, republish gap/year cap,
    ready bilingual characters) runs at publish."""
    require_admin(request)
    try:
        issue = database.create_issue(
            body.issue_key, body.title, body.starts_at, body.ends_at,
            body.character_ids, body.new_character_ids,
            body.carryover_character_ids)
    except database.IssueValidationError as e:
        raise ApiError(400, "issue_invalid", "; ".join(e.problems))
    return _admin_issue(issue)


@router.put("/issues/{issue_id}")
def admin_update_issue(issue_id: int, body: IssueUpdateIn,
                       request: Request):
    require_admin(request)
    try:
        issue = database.update_issue(
            issue_id, title=body.title,
            character_ids=body.character_ids,
            new_character_ids=body.new_character_ids,
            carryover_character_ids=body.carryover_character_ids)
    except database.IssueValidationError as e:
        raise ApiError(400, "issue_invalid", "; ".join(e.problems))
    if issue is None:
        raise ApiError(404, "issue_not_found", "issue not found")
    return _admin_issue(issue)


@router.delete("/issues/{issue_id}")
def admin_delete_issue(issue_id: int, request: Request):
    require_admin(request)
    try:
        deleted = database.delete_issue(issue_id)
    except database.IssueValidationError as e:
        raise ApiError(400, "issue_invalid", "; ".join(e.problems))
    if not deleted:
        raise ApiError(404, "issue_not_found", "issue not found")
    return {"deleted": True, "id": issue_id}


@router.post("/issues/{issue_id}/validate")
def admin_validate_issue(issue_id: int, request: Request):
    require_admin(request)
    issue = database.get_issue(issue_id)
    if issue is None:
        raise ApiError(404, "issue_not_found", "issue not found")
    problems, warnings = database.validate_issue_publish(issue)
    return {"id": issue_id, "valid": not problems,
            "problems": problems, "warnings": warnings}


@router.post("/issues/{issue_id}/publish")
def admin_publish_issue(issue_id: int, request: Request):
    require_admin(request)
    try:
        issue = database.publish_issue(issue_id)
    except database.IssueValidationError as e:
        raise ApiError(400, "issue_invalid", "; ".join(e.problems))
    if issue is None:
        raise ApiError(404, "issue_not_found", "issue not found")
    return _admin_issue(issue)

# ---------- character journal review flow (Batch 6, 定稿 §8) ----------
# Operator-only. The private truth is write-only through this API:
# it is encrypted into the vault on create and NEVER echoed back —
# lists show existence/version/status only. Audit rows carry the
# event id and action only, never private (or public) text.

class JournalBehaviorIn(BaseModel):
    model_config = {"extra": "forbid"}
    label: str = Field(..., max_length=64)
    scope: str = Field(default="global", max_length=32)
    scope_owner_id: str | None = Field(default=None, max_length=200)
    source: str | None = Field(default=None, max_length=64)
    starts_at: str | None = None
    ends_at: str | None = None


class JournalEventIn(BaseModel):
    # extra=forbid: user-memory fields (or anything unexpected)
    # are refused at the door — the journal must never absorb
    # user private memory (定稿 §8.6).
    model_config = {"extra": "forbid"}
    character_id: str = Field(..., max_length=16)
    public_text_zh: str = Field(default="", max_length=2000)
    public_text_en: str = Field(default="", max_length=4000)
    disclosed_text_zh: str = Field(default="", max_length=2000)
    disclosed_text_en: str = Field(default="", max_length=4000)
    private_truth: str | None = Field(default=None, max_length=8000)
    event_type: str = Field(default="activity", max_length=32)
    starts_at: str
    ends_at: str | None = None
    timezone: str = Field(default="UTC", max_length=64)
    location_zh: str = Field(default="", max_length=200)
    location_en: str = Field(default="", max_length=200)
    state_after_event: dict | None = None
    disclose_stage: str = Field(default="初识", max_length=16)
    event_level: str = Field(default="L1", max_length=8)
    source: str = Field(default="admin", max_length=64)
    supersedes_event_id: str | None = None
    related_event_id: str | None = None
    consistency_group: str | None = Field(default=None, max_length=100)
    behavior: JournalBehaviorIn | None = None


class JournalTransitionIn(BaseModel):
    model_config = {"extra": "forbid"}
    approved_by: str | None = Field(default=None, max_length=100)
    authorize_private_guard: bool = False


class JournalDisclosureIn(BaseModel):
    model_config = {"extra": "forbid"}
    device_id: str = Field(..., max_length=200)
    character_id: str = Field(..., max_length=16)
    event_id: str = Field(..., max_length=100)
    # Closed enum (review P1-2): this endpoint grants disclosed
    # text, so "disclosed" is the only level it may record; a
    # "public" mention record is written by the reply path only.
    disclosure_level: Literal["disclosed"] = "disclosed"


def _journal_audit(request: Request, action: str, event_id: str,
                   result: str) -> None:
    token = require_admin(request)
    try:
        database.record_audit_log(
            _operator_label(token), action, None,
            "journal", result, note=f"event:{event_id}")
    except Exception:
        pass  # audit is metadata-only; never block on it here


@router.get("/journal/events")
def admin_journal_events(request: Request,
                         character_id: str | None = None,
                         status: str | None = None,
                         limit: int = 200):
    require_admin(request)
    from . import journal_admin
    return journal_admin.list_events(character_id=character_id,
                                     status=status, limit=limit)


@router.post("/journal/events", status_code=201)
def admin_journal_create(body: JournalEventIn, request: Request):
    require_admin(request)
    from . import journal, journal_admin, journal_vault
    payload = body.model_dump(exclude_none=False)
    if payload.get("behavior"):
        payload["behavior"] = {
            k: v for k, v in payload["behavior"].items()
            if v is not None}
    try:
        created = journal_admin.create_event_bundle(payload)
    except (journal.JournalError, journal_vault.VaultError) as e:
        raise ApiError(400, "journal_event_rejected", str(e))
    _journal_audit(request, "journal_event_create",
                   created["event"]["event_id"], "draft")
    return created


@router.post("/journal/events/{event_id}/{action}")
def admin_journal_transition(event_id: str, action: str,
                             body: JournalTransitionIn,
                             request: Request):
    require_admin(request)
    if action not in ("approve", "reject", "revoke"):
        raise ApiError(404, "not_found", "unknown journal action")
    from . import journal, journal_admin, journal_vault
    status = {"approve": "approved", "reject": "rejected",
              "revoke": "revoked"}[action]
    try:
        result = journal_admin.transition_event(
            event_id, status, approved_by=body.approved_by,
            authorize_private_guard=body.authorize_private_guard)
    except (journal.JournalError, journal_vault.VaultError) as e:
        raise ApiError(400, "journal_transition_rejected", str(e))
    _journal_audit(request, "journal_event_transition",
                   event_id, status)
    return result


@router.post("/journal/disclosures", status_code=201)
def admin_journal_disclosure(body: JournalDisclosureIn,
                             request: Request):
    """Grant one user the disclosed text of one event version.
    Disclosure is per device: granting A never grants B."""
    require_admin(request)
    from . import journal
    event = journal.get_public_event(body.event_id)
    if event is None or event["character_id"] != body.character_id:
        raise ApiError(404, "journal_event_not_found",
                       "journal event not found")
    if event["status"] != "approved":
        raise ApiError(400, "journal_event_not_approved",
                       "only approved events can be disclosed")
    try:
        row = journal.record_disclosure(
            body.device_id, body.character_id, body.event_id,
            disclosed_version=event["version"],
            disclosure_level=body.disclosure_level,
            disclosure_source="admin")
    except journal.JournalError as e:
        raise ApiError(400, "journal_disclosure_rejected", str(e))
    _journal_audit(request, "journal_disclosure_grant",
                   body.event_id, body.disclosure_level)
    return row


@router.get("/journal/base-states")
def admin_journal_base_states(request: Request):
    require_admin(request)
    from . import journal
    return journal.list_base_states()


@router.get("/journal/characters/{character_id}/current-state")
def admin_journal_current_state(character_id: str, request: Request):
    require_admin(request)
    from . import journal
    try:
        return journal.current_state(character_id)
    except journal.JournalError as e:
        raise ApiError(404, "character_not_found", str(e))
