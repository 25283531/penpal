"""Backend high-severity security fixes H1–H4 (audit 2026-12-03).

Run with: python -m pytest tests/ -q

Covers:
- H1: 30-day token expiry + token_version revocation (logout,
  user password change / reset, one-time migration); old 3-segment
  tokens rejected; expired / wrong-version tokens rejected.
- H2: admin login lockout (3 failures -> IP locked 10 min, 4th
  attempt 429 + Retry-After), email login lockout (5 failures ->
  15 min), setup >= 8 chars, admin change-password >= 12 chars,
  and the split-model pitfall (an existing short admin password
  can still log in — login keeps the old 6-char minimum).
- H3: registration without birth_date refused (birth_date_required),
  including age:16 with no birth_date.
- H4: /auth/device refuses an email-bound device_id (403
  device_email_bound) while anonymous devices still get tokens.

Note: all test modules in one run share a single test database
(DATA_DIR is fixed by the first imported module), so every id /
email here is prefixed "h1h4-" and the admin fixture resets the
admin password + login-attempt log around each test.
"""
import base64
import hashlib
import hmac
import os
import tempfile
import time

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-h1h4-test-")
os.environ["JWT_SECRET"] = "test-secret"
for k in ("DASHSCOPE_API_KEY", "HUNYUAN_API_KEY", "SILICONFLOW_API_KEY",
          "ZHIPU_API_KEY", "GENERIC_LLM_API_KEY"):
    os.environ.pop(k, None)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import admin, auth, database, email_auth  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()  # TestClient without a context manager skips lifespan
client = TestClient(app)

ADMIN_PASSWORD = "AdminTest1234"  # 13 chars
ADMIN_URL = "/api/v1/admin/login"


@pytest.fixture(autouse=True)
def _admin_state():
    """Known admin password + a clean login-attempt log for each test;
    everything is cleared again afterwards so other modules are
    unaffected (in particular no lockout rows leak into their admin
    login tests)."""
    database.set_setting("admin.password_hash", admin.hash_password(ADMIN_PASSWORD))
    with database.connect() as conn:
        conn.execute("DELETE FROM login_attempts")
        conn.execute("DELETE FROM admin_sessions")
    yield
    database.set_setting("admin.password_hash", "")
    with database.connect() as conn:
        conn.execute("DELETE FROM login_attempts")
        conn.execute("DELETE FROM admin_sessions")


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _captcha():
    token, code, _png = email_auth.create_captcha()
    return token, code


def _register(email: str, password: str = "password123"):
    token, code = _captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": password, "age": 30,
        "birth_date": "1996-06-15",
        "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    return r.json()


def _craft_token(device_id: str, exp: int, version: int) -> str:
    """A well-signed 5-segment token with caller-chosen exp/version."""
    nonce = "00" * 16
    payload = f"{device_id}.{nonce}.{exp}.{version}"
    sig = hmac.new(
        auth._secret().encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    b64 = base64.urlsafe_b64encode(device_id.encode()).decode().rstrip("=")
    return f"{b64}.{nonce}.{exp}.{version}.{sig}"


def _craft_old_token(device_id: str) -> str:
    """The pre-H1 3-segment format: b64(device_id).nonce.sig."""
    nonce = "00" * 16
    payload = f"{device_id}.{nonce}"
    sig = hmac.new(
        auth._secret().encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    b64 = base64.urlsafe_b64encode(device_id.encode()).decode().rstrip("=")
    return f"{b64}.{nonce}.{sig}"


# ---------- H1: expiry + revocation ----------

def test_h1_issued_token_is_five_segments_with_30d_expiry():
    r = client.post("/api/v1/auth/device",
                    json={"device_id": "h1h4-anon-001", "birth_date": "1990-01-01"})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    parts = token.split(".")
    assert len(parts) == 5, token
    exp = int(parts[2])
    now = int(time.time())
    assert 29 * 86400 < exp - now <= 30 * 86400
    assert int(parts[3]) == (database.get_device("h1h4-anon-001") or {}).get("token_version", 0)


def test_h1_old_three_segment_token_rejected():
    client.post("/api/v1/auth/device",
                json={"device_id": "h1h4-anon-002", "birth_date": "1990-01-01"})
    old = _craft_old_token("h1h4-anon-002")
    r = client.get("/api/v1/auth/me", headers=_auth(old))
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "invalid_token"


def test_h1_expired_token_rejected():
    client.post("/api/v1/auth/device",
                json={"device_id": "h1h4-anon-003", "birth_date": "1990-01-01"})
    version = database.get_device("h1h4-anon-003")["token_version"]
    expired = _craft_token("h1h4-anon-003", int(time.time()) - 60, version)
    r = client.get("/api/v1/auth/me", headers=_auth(expired))
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "token_expired"


def test_h1_wrong_version_token_rejected():
    client.post("/api/v1/auth/device",
                json={"device_id": "h1h4-anon-004", "birth_date": "1990-01-01"})
    version = database.get_device("h1h4-anon-004")["token_version"]
    forged = _craft_token(
        "h1h4-anon-004", int(time.time()) + 3600, version + 1)
    r = client.get("/api/v1/auth/me", headers=_auth(forged))
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "token_revoked"


def test_h1_logout_revokes_token():
    r = client.post("/api/v1/auth/device",
                    json={"device_id": "h1h4-anon-005", "birth_date": "1990-01-01"})
    token = r.json()["token"]
    assert client.get("/api/v1/auth/me", headers=_auth(token)).status_code == 200
    r = client.post("/api/v1/auth/logout", headers=_auth(token))
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True}
    r = client.get("/api/v1/auth/me", headers=_auth(token))
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "token_revoked"
    # A fresh /auth/device call issues a new, working token.
    r = client.post("/api/v1/auth/device",
                    json={"device_id": "h1h4-anon-005", "birth_date": "1990-01-01"})
    assert r.status_code == 200, r.text
    assert client.get("/api/v1/auth/me",
                       headers=_auth(r.json()["token"])).status_code == 200


def test_h1_user_change_password_revokes_old_token():
    reg = _register("h1h4-changepw@example.com")
    old_token = reg["token"]
    database.set_user_verified("h1h4-changepw@example.com")
    r = client.post("/api/v1/auth/change-password", json={
        "current_password": "password123",
        "new_password": "newpassword123",
    }, headers=_auth(old_token))
    assert r.status_code == 200, r.text
    r = client.get("/api/v1/auth/me", headers=_auth(old_token))
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "token_revoked"
    # The new password logs in and yields a working token.
    r = client.post("/api/v1/auth/login-email", json={
        "email": "h1h4-changepw@example.com", "password": "newpassword123",
    })
    assert r.status_code == 200, r.text
    assert client.get("/api/v1/auth/me",
                       headers=_auth(r.json()["token"])).status_code == 200


def test_h1_reset_password_revokes_old_token():
    reg = _register("h1h4-resetpw@example.com")
    old_token = reg["token"]
    database.set_user_verified("h1h4-resetpw@example.com")
    code = email_auth.create_verification_code(
        "h1h4-resetpw@example.com", "reset")
    r = client.post("/api/v1/auth/reset-password", json={
        "email": "h1h4-resetpw@example.com", "code": code,
        "new_password": "resetpassword1",
    })
    assert r.status_code == 200, r.text
    r = client.get("/api/v1/auth/me", headers=_auth(old_token))
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "token_revoked"


def test_h1_migration_marker_and_bump_are_idempotent():
    # The marker is set by init_db on the shared test DB.
    assert database.get_setting("security.token_version_migrated") == "1"
    device = database.get_or_create_device("h1h4-migrate-dev", birth_date="1990-01-01")
    assert device["token_version"] == 0
    # Simulate a pre-migration DB: clear the marker, run again.
    database.set_setting("security.token_version_migrated", "")
    database._migrate_token_versions()
    assert database.get_device("h1h4-migrate-dev")["token_version"] == 1
    assert database.get_setting("security.token_version_migrated") == "1"
    # A second run changes nothing.
    database._migrate_token_versions()
    assert database.get_device("h1h4-migrate-dev")["token_version"] == 1
    with database.connect() as conn:
        conn.execute("DELETE FROM devices WHERE device_id = 'h1h4-migrate-dev'")


# ---------- H2: login brute-force protection + password length ----------

def test_h2_admin_login_locks_ip_after_3_failures():
    c = TestClient(app)
    for _ in range(3):
        r = c.post(ADMIN_URL, json={"password": "WrongPass999"})
        assert r.status_code == 401, r.text
        assert r.json()["code"] == "admin_wrong_password"
    # 4th attempt inside the window: 429 + Retry-After, and the
    # correct password is locked out too.
    r = c.post(ADMIN_URL, json={"password": "WrongPass999"})
    assert r.status_code == 429, r.text
    assert r.json()["code"] == "rate_limited"
    assert int(r.headers.get("retry-after", "0")) > 0
    r = c.post(ADMIN_URL, json={"password": ADMIN_PASSWORD})
    assert r.status_code == 429, r.text
    # A successful login clears the failure log, so the lock lifts.
    database.clear_login_failures("admin", "testclient")
    r = c.post(ADMIN_URL, json={"password": ADMIN_PASSWORD})
    assert r.status_code == 200, r.text


def test_h2_email_login_locks_ip_plus_account_after_5_failures():
    _register("h1h4-locked@example.com")
    c = TestClient(app)
    for _ in range(5):
        r = c.post("/api/v1/auth/login-email", json={
            "email": "h1h4-locked@example.com", "password": "WrongPass999",
        })
        assert r.status_code == 401, r.text
        assert r.json()["code"] == "invalid_credentials"
    r = c.post("/api/v1/auth/login-email", json={
        "email": "h1h4-locked@example.com", "password": "WrongPass999",
    })
    assert r.status_code == 429, r.text
    assert r.json()["code"] == "rate_limited"
    assert int(r.headers.get("retry-after", "0")) > 0
    # The right password is locked out too while the lock holds...
    r = c.post("/api/v1/auth/login-email", json={
        "email": "h1h4-locked@example.com", "password": "password123",
    })
    assert r.status_code == 429, r.text
    # ...but a different account from the same IP is NOT locked
    # (the email lock is per IP+account).
    _register("h1h4-other@example.com")
    r = c.post("/api/v1/auth/login-email", json={
        "email": "h1h4-other@example.com", "password": "password123",
    })
    assert r.status_code == 200, r.text
    # Clearing the failures lifts the lock.
    database.clear_login_failures("email", "testclient",
                                  "h1h4-locked@example.com")
    r = c.post("/api/v1/auth/login-email", json={
        "email": "h1h4-locked@example.com", "password": "password123",
    })
    assert r.status_code == 200, r.text


def test_h2_admin_setup_requires_8_chars(monkeypatch):
    monkeypatch.setenv("PENPAL_ADMIN_SETUP_TOKEN", "test-setup-token-0123456789")
    database.set_setting("admin.password_hash", "")
    with database.connect() as conn:
        conn.execute("DELETE FROM admin_sessions")
    c = TestClient(app)
    r = c.post("/api/v1/admin/setup", json={
        "password": "short77", "setup_token": "test-setup-token-0123456789"})
    assert r.status_code == 422, r.text  # 7 chars < 8
    r = c.post("/api/v1/admin/setup", json={
        "password": "eight888", "setup_token": "test-setup-token-0123456789"})
    assert r.status_code == 200, r.text  # exactly 8 chars is fine


def test_h2_existing_short_admin_password_can_still_log_in():
    # The split-model pitfall: an admin password set under the old
    # 6-char rule must not be locked out by validation — login keeps
    # min_length=6, so a 6-char password still verifies (401 only
    # when it is wrong). The 12-char rule bites at change time.
    database.set_setting("admin.password_hash",
                         admin.hash_password("six666"))
    c = TestClient(app)
    r = c.post(ADMIN_URL, json={"password": "six666"})
    assert r.status_code == 200, r.text
    r = c.post(ADMIN_URL, json={"password": "six667"})
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "admin_wrong_password"


def test_h2_admin_change_password_requires_12_chars():
    c = TestClient(app)
    r = c.post(ADMIN_URL, json={"password": ADMIN_PASSWORD})
    assert r.status_code == 200, r.text
    r = c.post("/api/v1/admin/change-password", json={
        "current_password": ADMIN_PASSWORD, "new_password": "ElevenChar1",
    })
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "admin_password_too_short"
    assert r.json()["detail"] == "新密码至少 12 位"
    r = c.post("/api/v1/admin/change-password", json={
        "current_password": ADMIN_PASSWORD, "new_password": "TwelveChars12",
    })
    assert r.status_code == 200, r.text


# ---------- H3: birth_date required at registration ----------

def test_h3_register_without_birth_date_refused():
    token, code = _captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": "h1h4-nobd@example.com", "password": "password123",
        "age": 30, "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "birth_date_required"
    assert database.get_user_by_email("h1h4-nobd@example.com") is None


def test_h3_register_age_16_without_birth_date_refused():
    # The audit's bypass: age 16, no birth_date — previously this
    # registered with minor_mode; now it is refused outright.
    token, code = _captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": "h1h4-age16@example.com", "password": "password123",
        "age": 16, "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "birth_date_required"
    assert database.get_user_by_email("h1h4-age16@example.com") is None


# ---------- H4: device_id is not identity for bound devices ----------

def test_h4_auth_device_refuses_email_bound_device():
    reg = _register("h1h4-bound@example.com")
    bound_device = reg["device_id"]
    assert bound_device.startswith("email-")
    r = client.post("/api/v1/auth/device",
                    json={"device_id": bound_device, "age": 30})
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "device_email_bound"
    assert "token" not in r.json()
    # The owner can still log in by email and get a working token.
    r = client.post("/api/v1/auth/login-email", json={
        "email": "h1h4-bound@example.com", "password": "password123",
    })
    assert r.status_code == 200, r.text
    assert client.get("/api/v1/auth/me",
                       headers=_auth(r.json()["token"])).status_code == 200


def test_h4_auth_device_still_issues_for_anonymous_device():
    r = client.post("/api/v1/auth/device",
                    json={"device_id": "h1h4-anon-006", "birth_date": "1990-01-01"})
    assert r.status_code == 200, r.text
    assert r.json()["token"]
    assert client.get("/api/v1/auth/me",
                       headers=_auth(r.json()["token"])).status_code == 200
