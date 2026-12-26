"""Dual-review round 1 fixes (2026-12-21): member choice quota +
re-lock, photo signing subkey/7d TTL, crisis reply_count,
smtp.from validation, deploy compose production defaults."""
import hashlib
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-review1-test-")
os.environ["JWT_SECRET"] = "test-secret"

from fastapi.testclient import TestClient  # noqa: E402

from app import admin, billing, database  # noqa: E402
from app.main import _photo_secret, _sign_photo_url, app  # noqa: E402

database.init_db()
client = TestClient(app)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _registered(email):
    from app import email_auth

    token, code, _png = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": "password123",
        "birth_date": "1996-06-15", "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    return r.json()["token"], r.json()["device_id"]


def _subscribe(device_id, tier, days=30):
    database.upsert_subscription(
        device_id=device_id, platform="google",
        product_id=f"penpal_{tier}_monthly", tier=tier,
        purchase_token_hash=hashlib.sha256(
            f"r1-{device_id}-{tier}".encode()).hexdigest(),
        original_transaction_id=None, status="active",
        expires_at=(datetime.now(timezone.utc)
                    + timedelta(days=days)).isoformat(),
        auto_renew=True,
    )
    if days > 0:
        assert billing.current_tier(device_id) == tier


def _archive_all_issues():
    """Monthly issue: member choice redeems archive pen pals;
    current/grace listing already grants writing. Move the
    seeded inaugural issue into the past for choice tests."""
    with database.connect() as conn:
        conn.execute(
            "UPDATE issues SET starts_at = '2020-01-01T00:00:00+08:00',"
            " ends_at = '2020-02-01T00:00:00+08:00',"
            " grace_until = '2020-02-08T00:00:00+08:00'")


def test_member_choice_quota_3_per_30d():
    _archive_all_issues()
    tok, device_id = _registered("r1-quota@example.com")
    _subscribe(device_id, "member")
    locked = [c for c in client.get(
        "/api/v1/characters", headers=_auth(tok)).json()
        if not c["unlocked"]]
    assert len(locked) >= 4
    for char in locked[:3]:
        r = client.post(f"/api/v1/unlocks/{char['id']}/open",
                        headers=_auth(tok))
        assert r.status_code == 200, r.text
    r = client.post(f"/api/v1/unlocks/{locked[3]['id']}/open",
                    headers=_auth(tok))
    assert r.status_code == 403
    assert r.json()["code"] == "member_choice_quota_exceeded"
    # Re-opening an already-open choice does not consume quota.
    r = client.post(f"/api/v1/unlocks/{locked[0]['id']}/open",
                    headers=_auth(tok))
    assert r.status_code == 200, r.text


def test_member_choice_communicated_never_relocks():
    tok, device_id = _registered("r1-comm@example.com")
    _subscribe(device_id, "member")
    r = client.post("/api/v1/unlocks/HK01/open", headers=_auth(tok))
    assert r.status_code == 200, r.text
    r = client.post("/api/v1/letters", headers=_auth(tok), json={
        "character_id": "HK01", "text": "你好，香港的朋友。"})
    assert r.status_code == 201, r.text
    _subscribe(device_id, "member", days=-1)
    assert billing.current_tier(device_id) == "free"
    r = client.get("/api/v1/characters/HK01", headers=_auth(tok))
    assert r.json()["unlocked"] is True  # written to: permanent


def test_photo_secret_is_domain_separated_subkey():
    expected = __import__("hmac").new(
        b"test-secret", b"photo-url-signing", hashlib.sha256).digest()
    assert _photo_secret() == expected
    assert _photo_secret() != b"test-secret"


def test_photo_url_ttl_7_days():
    url = _sign_photo_url("/static/photos/US01/life1.jpg")
    exp = int(url.split("exp=")[1].split("&")[0])
    now = int(time.time())
    assert now + 6 * 86400 < exp <= now + 7 * 86400 + 86400


def test_crisis_reply_not_counted_for_photo_layers():
    _tok, device_id = _registered("r1-crisis@example.com")
    database.create_reply_letter(device_id, "UK01", "第一封。")
    user = database.create_user_letter(
        device_id, "UK01", "我很难受。", "2026-12-21T00:00:00+00:00", False)
    database.claim_and_create_reply(
        device_id, user["id"], "UK01",
        "我是 AI 生成的虚拟人物，不是心理咨询师。"
        "全国统一心理援助热线 12356。",
        violation_type="危机转介")
    counts = database.reply_counts_by_character(device_id)
    assert counts.get("UK01") == 1  # crisis template excluded


def test_smtp_from_validation():
    assert admin._validate_settings(
        {"smtp.from": "support@slowfriend.app"})["smtp.from"] \
        == "support@slowfriend.app"
    assert admin._validate_settings({"smtp.from": ""})["smtp.from"] == ""
    for bad in ("not-an-email", "a@b\r\nBcc: x@y.z"):
        try:
            admin._validate_settings({"smtp.from": bad})
        except Exception as e:  # ApiError
            assert getattr(e, "code", "") == "invalid_smtp_from"
        else:
            raise AssertionError(f"accepted bad smtp.from: {bad!r}")


def test_deploy_compose_production_defaults():
    compose = (Path(__file__).resolve().parents[2]
               / "deploy" / "slowfriend-sg" / "docker-compose.yml")
    text = compose.read_text()
    assert "${BILLING_ENVIRONMENT:-production}" in text
    # Crisis fallback region must be explicit in .env; a silent
    # US default mismatched the real (CN test) deployment.
    assert "${CRISIS_REGION:?" in text
    assert "CRISIS_REGION:-" not in text
    assert '"sandbox"' not in text
