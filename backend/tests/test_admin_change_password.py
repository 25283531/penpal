"""Penpal admin change-password tests.

Run with: python -m pytest tests/ -q
"""
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-admin-pw-test-")
os.environ["JWT_SECRET"] = "test-secret"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import admin, database  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)

OLD_PASSWORD = "TestPass123"
NEW_PASSWORD = "NewPass45678"  # 12 chars: admin change-password now requires >= 12

CHANGE_URL = "/api/v1/admin/change-password"


@pytest.fixture(autouse=True)
def _admin_password():
    """Set the admin password for each test, then clear it again.

    All test modules in this run share one test database (DATA_DIR is
    fixed by the first imported module), so a password left behind here
    would break test_penpal's expectation of a fresh admin setup.
    """
    database.set_setting("admin.password_hash", admin.hash_password(OLD_PASSWORD))
    yield
    database.set_setting("admin.password_hash", "")
    with database.connect() as conn:
        conn.execute("DELETE FROM admin_sessions")


def _login(password: str = OLD_PASSWORD) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/v1/admin/login", json={"password": password})
    assert r.status_code == 200, r.text
    return c


def _login_fails(password: str) -> None:
    c = TestClient(app)
    r = c.post("/api/v1/admin/login", json={"password": password})
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "admin_wrong_password"


# ---------- auth gating ----------

def test_change_password_requires_login():
    anon = TestClient(app)
    r = anon.post(CHANGE_URL, json={
        "current_password": OLD_PASSWORD, "new_password": NEW_PASSWORD,
    })
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "admin_login_required"


# ---------- wrong current password ----------

def test_change_password_wrong_current_password():
    c = _login()
    r = c.post(CHANGE_URL, json={
        "current_password": "WrongPass999", "new_password": NEW_PASSWORD,
    })
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "admin_wrong_password"
    assert r.json()["detail"] == "当前密码错误"
    # the old password still works — nothing was changed
    _login(OLD_PASSWORD)


# ---------- new password too short ----------

def test_change_password_too_short():
    c = _login()
    r = c.post(CHANGE_URL, json={
        "current_password": OLD_PASSWORD, "new_password": "short7",
    })
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "admin_password_too_short"
    assert r.json()["detail"] == "新密码至少 12 位"
    # an 11-char password is still too short under the 12-char rule
    r = c.post(CHANGE_URL, json={
        "current_password": OLD_PASSWORD, "new_password": "ElevenChar1",
    })
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "admin_password_too_short"
    assert r.json()["detail"] == "新密码至少 12 位"
    # the password was not changed
    _login(OLD_PASSWORD)
    _login_fails(NEW_PASSWORD)


# ---------- success: old password stops working ----------

def test_change_password_success_old_password_rejected():
    c = _login()
    r = c.post(CHANGE_URL, json={
        "current_password": OLD_PASSWORD, "new_password": NEW_PASSWORD,
    })
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True}
    assert OLD_PASSWORD not in r.text and NEW_PASSWORD not in r.text
    _login_fails(OLD_PASSWORD)


# ---------- success: new password works ----------

def test_change_password_success_new_password_works():
    c = _login()
    r = c.post(CHANGE_URL, json={
        "current_password": OLD_PASSWORD, "new_password": NEW_PASSWORD,
    })
    assert r.status_code == 200, r.text
    _login(NEW_PASSWORD)


# ---------- other sessions revoked, current session kept ----------

def test_change_password_revokes_other_sessions():
    current = _login()
    other = _login()
    # both sessions are valid before the change
    assert current.get("/api/v1/admin/dashboard").status_code == 200
    assert other.get("/api/v1/admin/dashboard").status_code == 200

    r = current.post(CHANGE_URL, json={
        "current_password": OLD_PASSWORD, "new_password": NEW_PASSWORD,
    })
    assert r.status_code == 200, r.text

    # the session that made the change still works — no re-login needed
    assert current.get("/api/v1/admin/dashboard").status_code == 200
    # the other session is revoked
    r = other.get("/api/v1/admin/dashboard")
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "admin_login_required"
