"""Anonymous browsing needs no age; claiming an age is gated 18+.

Merged semantics (2026-12-20, crisis/18+ branch + main H1-H4):
- a brand-new anonymous device (no age, no birth_date) gets 200
  with age NULL / minor_mode protective-on / is_adult NULL, and
  can browse the character list read-only (first launch must
  never fail);
- a NEW device claiming an age must prove 18+ via birth_date:
  age-only payloads are refused (400 birth_date_required) and
  under-18 / malformed / future birth dates are refused with
  their stable codes — the legacy age-only registration path is
  closed;
- re-authenticating an existing unbound device without age
  still works (old devices are never re-gated);
- [RED LINE] email registration REFUSES the legacy age-only
  path (H3) and under-18s by birth date.
"""
import os
import tempfile
from datetime import date, timedelta

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-anon-age-test-")
os.environ["JWT_SECRET"] = "test-secret"
for k in ("DASHSCOPE_API_KEY", "HUNYUAN_API_KEY", "SILICONFLOW_API_KEY",
          "ZHIPU_API_KEY", "GENERIC_LLM_API_KEY"):
    os.environ.pop(k, None)

from fastapi.testclient import TestClient  # noqa: E402

from app import database, email_auth  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()  # TestClient without a context manager skips lifespan
client = TestClient(app)


def _years_ago_iso(n: int, days_offset: int = 0) -> str:
    today = date.today()
    try:
        d = today.replace(year=today.year - n)
    except ValueError:  # Feb 29 -> Feb 28
        d = today.replace(year=today.year - n, day=28)
    return (d + timedelta(days=days_offset)).isoformat()


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_fresh_anonymous_device_gets_token_without_age():
    r = client.post("/api/v1/auth/device", json={"device_id": "anon-fresh-001"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token"]
    assert body["age"] is None
    # Protective default until 18+ is proven.
    assert body["minor_mode"] is True
    assert body["is_adult"] is None
    assert database.get_device("anon-fresh-001")["age"] is None
    chars = client.get("/api/v1/characters", headers=_auth(body["token"]))
    assert chars.status_code == 200, chars.text
    assert len(chars.json()) >= 1


def test_age_claim_on_new_device_is_gated():
    # Age-only payloads: refused whatever the declared age.
    for device_id, age in (("anon-gate-13", 13), ("anon-gate-16", 16),
                           ("anon-gate-30", 30)):
        r = client.post("/api/v1/auth/device",
                        json={"device_id": device_id, "age": age})
        assert r.status_code == 400, r.text
        assert r.json()["code"] == "birth_date_required"
        assert database.get_device(device_id) is None
    # Under-18 birth date: refused, nothing stored.
    r = client.post("/api/v1/auth/device", json={
        "device_id": "anon-gate-u18", "birth_date": _years_ago_iso(17)})
    assert r.status_code == 400 and r.json()["code"] == "age_under_18"
    assert database.get_device("anon-gate-u18") is None
    # Malformed / future birth dates: stable codes, nothing stored.
    r = client.post("/api/v1/auth/device", json={
        "device_id": "anon-gate-badbd", "birth_date": "2008/11/22"})
    assert r.status_code == 400 and r.json()["code"] == "invalid_birth_date"
    r = client.post("/api/v1/auth/device", json={
        "device_id": "anon-gate-futurebd",
        "birth_date": (date.today() + timedelta(days=1)).isoformat()})
    assert r.status_code == 400
    assert r.json()["code"] == "birth_date_in_future"


def test_existing_device_reauth_without_age_still_works():
    r = client.post("/api/v1/auth/device", json={
        "device_id": "anon-reauth-001", "birth_date": _years_ago_iso(30)})
    assert r.status_code == 200, r.text
    r = client.post("/api/v1/auth/device", json={"device_id": "anon-reauth-001"})
    assert r.status_code == 200, r.text
    assert r.json()["age"] == 30
    assert r.json()["minor_mode"] is False


def _register(email: str, birth_date: str | None = None,
              age: int | None = None):
    token, code, _png = email_auth.create_captcha()
    body: dict = {
        "email": email, "password": "password123",
        "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    }
    if birth_date is not None:
        body["birth_date"] = birth_date
    if age is not None:
        body["age"] = age
    return client.post("/api/v1/auth/register", json=body)


def test_register_legacy_age_only_refused():
    # H3: old apps that only send an `age` number no longer register
    # at all — birth_date is required, so the 18+ gate cannot be
    # bypassed by omitting it.
    r = _register("anon-gate-age30@example.com", age=30)
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "birth_date_required"
    assert database.get_user_by_email("anon-gate-age30@example.com") is None
    r = _register("anon-gate-age16@example.com", age=16)
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "birth_date_required"
    assert database.get_user_by_email("anon-gate-age16@example.com") is None
    # Under 14: likewise refused for the missing birth date.
    r = _register("anon-gate-age13@example.com", age=13)
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "birth_date_required"
    assert database.get_user_by_email("anon-gate-age13@example.com") is None
    # Neither birth_date nor age: refused for the missing birth date.
    r = _register("anon-gate-noage@example.com")
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "birth_date_required"
    assert database.get_user_by_email("anon-gate-noage@example.com") is None


def test_register_under_18_still_refused():
    r = _register("anon-gate-u18@example.com",
                  birth_date=_years_ago_iso(17))
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "age_under_18"
    assert database.get_user_by_email("anon-gate-u18@example.com") is None
