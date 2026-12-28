"""Invite code channel: stable per-account code + link, redeem by a
new account before its first letter, existing referral rules apply
(no self-referral, single binding, inviter never echoed)."""
import os
import tempfile

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-invite-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from fastapi.testclient import TestClient  # noqa: E402

from app import database, email_auth  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)
_n = [0]


def _registered() -> tuple[str, str]:
    _n[0] += 1
    token, code, _png = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": f"invite{_n[0]}@example.com", "password": "password123",
        "birth_date": "1996-06-15", "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    return r.json()["token"], r.json()["device_id"]


def _auth(t):
    return {"Authorization": f"Bearer {t}"}


def test_invite_code_stable_and_link():
    tok, _dev = _registered()
    r1 = client.get("/api/v1/invite", headers=_auth(tok))
    r2 = client.get("/api/v1/invite", headers=_auth(tok))
    assert r1.status_code == 200, r1.text
    assert r1.json()["code"] == r2.json()["code"]
    assert r1.json()["code"].startswith("SF-")
    assert r1.json()["link"].endswith(r1.json()["code"])
    assert r1.json()["milestones"] == [1, 10, 30, 40, 50]


def test_redeem_flow_and_rules():
    inv_tok, inv_dev = _registered()
    code = client.get("/api/v1/invite", headers=_auth(inv_tok)).json()["code"]
    new_tok, _new_dev = _registered()
    # lowercase / no prefix normalises
    r = client.post("/api/v1/invite/redeem",
                    json={"code": code.lower()}, headers=_auth(new_tok))
    assert r.status_code == 201, r.text
    assert "inviter_device_id" not in r.json()
    # second redeem by same account: idempotent same-inviter row
    r = client.post("/api/v1/invite/redeem",
                    json={"code": code}, headers=_auth(new_tok))
    assert r.status_code == 201, r.text
    # another inviter cannot steal the binding
    other_tok, _ = _registered()
    other_code = client.get(
        "/api/v1/invite", headers=_auth(other_tok)).json()["code"]
    r = client.post("/api/v1/invite/redeem",
                    json={"code": other_code}, headers=_auth(new_tok))
    assert r.status_code == 409
    assert r.json()["code"] == "referral_already_recorded"
    # self-redeem rejected
    r = client.post("/api/v1/invite/redeem",
                    json={"code": code}, headers=_auth(inv_tok))
    assert r.status_code == 400
    assert r.json()["code"] == "self_referral"
    # unknown code
    fresh_tok, _ = _registered()
    r = client.post("/api/v1/invite/redeem",
                    json={"code": "SF-ZZZZ-ZZZZ"}, headers=_auth(fresh_tok))
    assert r.status_code == 404
    assert r.json()["code"] == "invite_code_not_found"
    assert database.referral_count(inv_dev) == 0  # not successful yet


def test_rotate_revokes_old_code():
    tok, _dev = _registered()
    old = client.get("/api/v1/invite", headers=_auth(tok)).json()["code"]
    r = client.post("/api/v1/invite/rotate", headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["code"] != old
    new_tok, _ = _registered()
    r = client.post("/api/v1/invite/redeem",
                    json={"code": old}, headers=_auth(new_tok))
    assert r.status_code == 404
