"""Penpal M0 tests — run with: python -m pytest tests/ -q

Covers the M0 backend rules end to end against a TestClient with an
isolated temp DATA_DIR. No paid API is called: no LLM provider key is
set, so reply generation without a mock stays queued (never a fake
reply). LLM generation is tested with generate_reply_text mocked.
"""
import json
import os
import sqlite3
import stat
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-test-")
os.environ["JWT_SECRET"] = "test-secret"
for k in ("DASHSCOPE_API_KEY", "HUNYUAN_API_KEY", "SILICONFLOW_API_KEY",
          "ZHIPU_API_KEY", "GENERIC_LLM_API_KEY"):
    os.environ.pop(k, None)

from app.main import app  # noqa: E402
from app import database  # noqa: E402
from app.characters import BY_ID  # noqa: E402

database.init_db()  # TestClient without a context manager skips lifespan
client = TestClient(app)


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _new_device(device_id: str) -> str:
    r = client.post("/api/v1/auth/device", json={"device_id": device_id, "birth_date": "1990-01-01"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _registered(email: str) -> tuple[str, str]:
    """Register an email account (unverified) and return (token, device_id).

    Sending letters needs a registered account — anonymous devices are
    read-only (403 anonymous_letter_forbidden) — so every test that
    sends a letter uses this helper instead of _new_device.
    """
    from app import email_auth

    token, code, _png = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": "password123", "age": 30,
        # Registration requires a birth date (18+ gate); the age
        # number alone never registers. birth_date wins over age.
        "birth_date": "1996-06-15",
        "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    return body["token"], body["device_id"]


def _send(token: str, character_id: str, text: str = "你好，我是新来的笔友。"):
    return client.post(
        "/api/v1/letters",
        json={"character_id": character_id, "text": text},
        headers=_auth(token),
    )


# ---------- health / config ----------

def test_health_port_7000():
    from app.config import settings

    assert settings.PORT == 7000
    assert str(settings.DB_PATH).endswith("penpal.db")
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["port"] == 7000
    assert "phase1_free" not in body
    assert body["billing"] == {
        "google_configured": False, "apple_configured": False,
    }
    assert body["providers_configured"] == []


def test_llm_providers_five_only_no_doubao():
    tok = _new_device("prov-device-001")
    r = client.get("/api/v1/llm/providers", headers=_auth(tok))
    assert r.status_code == 200
    assert {p["id"] for p in r.json()} == {"qwen", "hunyuan", "siliconflow", "zhipu", "deepinfra"}
    assert all(p["configured"] is False for p in r.json())
    from app.llm import _provider_config, LLMProviderError

    with pytest.raises(LLMProviderError):
        _provider_config("doubao")


# ---------- auth / age gate ----------

def test_auth_age_gate():
    # neither age nor birth_date: anonymous read-only browsing device
    r = client.post("/api/v1/auth/device", json={"device_id": "age-missing-001"})
    assert r.status_code == 200, r.text
    assert r.json()["age"] is None
    assert r.json()["age_source"] == "unknown"
    # age-only registration is closed for new devices, any age
    for device_id, age in (("age-13-001", 13), ("age-16-001", 16),
                           ("age-30-001", 30)):
        r = client.post("/api/v1/auth/device",
                        json={"device_id": device_id, "age": age})
        assert r.status_code == 400, r.text
        assert r.json()["code"] == "birth_date_required"
    # birth_date 18+: adult, minor mode off
    r = client.post("/api/v1/auth/device", json={
        "device_id": "age-adult-001", "birth_date": "1990-01-01"})
    assert r.status_code == 200, r.text
    assert r.json()["minor_mode"] is False
    assert r.json()["plan"] == "free"

    r = client.get("/api/v1/characters")
    assert r.status_code == 401  # auth required


def test_membership_status_no_subscription_is_free():
    tok = _new_device("member-device-001")
    r = client.get("/api/v1/membership/status", headers=_auth(tok))
    assert r.status_code == 200
    body = r.json()
    assert body["plan"] == "free"
    assert body["tier"] == "free"
    assert body["entitled"] is False
    assert body["subscription_status"] == "none"
    assert body["product_id"] is None
    assert body["platform"] is None
    assert body["expires_at"] is None
    assert body["auto_renew"] is False
    assert body["max_active_characters"] == 1
    assert body["daily_send_cap"] == 1
    assert body["reply_interval_days"] == 3
    # No fake phase/prices: prices live in the stores only.
    for gone in ("phase1_free", "paywalled",
                 "price_member_cny", "price_premium_cny"):
        assert gone not in body


# ---------- characters ----------

def test_characters_seed_21_intl_default_six_locked_rest():
    tok = _new_device("char-device-001")
    r = client.get("/api/v1/characters", headers=_auth(tok))
    assert r.status_code == 200
    chars = r.json()
    assert [c["id"] for c in chars] == [
        "US01", "US02", "US03", "US04", "US05", "US06",
        "UK01", "UK02", "UK03", "CA01", "CA02", "CA03",
        "AU01", "AU02", "AU03", "SG01", "SG02",
        "TW01", "TW02", "HK01", "AI01",
    ]
    us01 = chars[0]
    assert us01["name"] == BY_ID["US01"]["name"]
    assert us01["age"] == BY_ID["US01"]["age"]
    assert us01["occupation"] == BY_ID["US01"]["occupation"]
    assert us01["relationship"] == "知己"
    assert us01["is_ai"] is True
    assert us01["ai_label"] == "AI 生成 · 虚拟人物"
    # Final photos ready for the new cast:
    # never claimed ready/generated.
    assert us01["photo_url"] == "/static/photos/US01/avatar.jpg"
    assert us01["photo_status"] == "ready"
    assert len(us01["photos"]) == 3
    # P2: life layers start unopened (URL withheld) for a fresh user.
    assert all(p["photo_url"] is None and p["opened"] is False
               for p in us01["photos"])
    assert all(p["is_placeholder"] is False for p in us01["photos"])
    assert all(p["label"] == "AI 生成 · 虚拟人物" for p in us01["photos"])
    # Default pool is exactly the 6 default-unlocked characters.
    default_unlocked = {"US01", "UK01", "CA01", "AU01", "SG01", "AI01"}
    for c in chars:
        assert c["unlocked"] is (c["id"] in default_unlocked), c["id"]

    # US02 (first in UNLOCK_ORDER) is seeded but locked, not 404.
    r = client.get("/api/v1/characters/US02", headers=_auth(tok))
    assert r.status_code == 200
    assert r.json()["unlocked"] is False
    assert r.json()["name"] == BY_ID["US02"]["name"]

    # Life history is verbatim in the DB seed and in the LLM system
    # prompt (exactly once; context dedup), not invented on the fly.
    db_char = database.get_character("US01")
    assert db_char["life_history"] == BY_ID["US01"]["life_history"]
    from app import llm
    from app.context import build_reply_context

    prompt = llm.build_system_prompt(db_char, "zh-Hans")
    assert prompt.count(BY_ID["US01"]["life_history"]) == 1
    ctx = build_reply_context("char-device-001", "US01")
    assert BY_ID["US01"]["life_history"] not in ctx


# ---------- letters: send, turn-taking, daily cap, 2000-char limit ----------

def test_send_letter_first_letter_same_day():
    tok, _device_id = _registered("send@example.com")
    r = _send(tok, "US01", "你好，我最近在想要不要换工作。")
    assert r.status_code == 201, r.text
    letter = r.json()
    assert letter["direction"] == "user"
    assert letter["status"] == "in_transit"
    assert letter["is_first"] is True
    assert "T" in letter["reply_due_at"]  # first letter: timestamp due (delay 0 in tests)
    assert letter["ai_generated"] is False

    # points: login +1 (registration) + write +1
    r = client.get("/api/v1/points", headers=_auth(tok))
    assert r.json()["points"] == 2

    # turn-taking: a second letter to US01 while one is outstanding -> 409
    r = _send(tok, "US01", "再写一封。")
    assert r.status_code == 409, r.text

    # daily cap: even to a DIFFERENT character, after 1 send today -> 429
    r = _send(tok, "UK01", "你好。")
    assert r.status_code == 429, r.text


def test_letter_2000_char_limit():
    tok, _device_id = _registered("limit@example.com")
    r = _send(tok, "US01", "字" * 2001)
    assert r.status_code == 400, r.text
    r = _send(tok, "US01", "字" * 2000)
    assert r.status_code == 201, r.text
    assert len(r.json()["text"]) == 2000


def test_premium_can_send_to_more_characters_same_day():
    tok, device_id = _registered("premium@example.com")
    # Premium comes from a store-verified subscription row, never
    # from flipping devices.plan (that path no longer exists).
    assert not hasattr(database, "set_device_plan")
    from datetime import datetime, timedelta, timezone

    database.upsert_subscription(
        device_id=device_id, platform="google",
        product_id="penpal_premium_monthly", tier="premium",
        purchase_token_hash="0" * 64, original_transaction_id=None,
        status="active",
        expires_at=(datetime.now(timezone.utc)
                    + timedelta(days=30)).isoformat(),
        auto_renew=True,
    )
    for cid in ("US01", "UK01"):
        r = _send(tok, cid, f"你好，{cid}，我是新笔友。")
        assert r.status_code == 201, r.text
    # free tier would have been capped at 1; premium cap is 5
    r = client.get("/api/v1/membership/status", headers=_auth(tok))
    assert r.json()["daily_send_cap"] == 5
    assert r.json()["max_active_characters"] == 5


def test_second_character_blocked_while_one_active_free():
    tok, device_id = _registered("slot@example.com")
    r = _send(tok, "US01", "你好。")
    assert r.status_code == 201
    # The daily cap (1) already blocks a second send today; to test the
    # slot rule itself, end US01 and try UK01 tomorrow's cap via DB date
    # manipulation is covered by the cap test — here check the slot
    # error path directly at the database layer:
    with pytest.raises(ValueError):
        database.start_relationship(device_id, "UK01", max_active=1)


# ---------- reply scheduling: first same day, then free 3 days ----------

def test_reply_schedule_first_same_day_then_free_3_days():
    tok, _device_id = _registered("sched@example.com")
    r = _send(tok, "US01", "你好，这是我的第一封信。")
    first_id = r.json()["id"]

    fake_reply = "我是林澈，谢谢你的来信。你说的换工作，我想先陪你把这件事拆开看看。"
    with patch("app.replies.generate_reply_text", return_value=fake_reply):
        r = client.post("/api/v1/letters/process-due", json={}, headers=_auth(tok))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["replied"] == 1
        assert body["details"][0]["status"] == "replied"

    # the reply is stored, labelled AI, and the user letter is replied
    r = client.get("/api/v1/letters?character_id=US01", headers=_auth(tok))
    thread = r.json()
    assert len(thread) == 2
    reply = thread[1]
    assert reply["direction"] == "ai"
    assert reply["text"] == fake_reply
    assert reply["ai_generated"] is True
    assert reply["ai_label"] == "AI 生成"
    assert thread[0]["status"] == "replied"

    # read the reply: +1 point, once only
    r = client.post(f"/api/v1/letters/{reply['id']}/read", headers=_auth(tok))
    assert r.status_code == 200 and r.json()["points_awarded"] == 1
    r = client.post(f"/api/v1/letters/{reply['id']}/read", headers=_auth(tok))
    assert r.json()["points_awarded"] == 0

    # second letter: NOT due the same day (free = +3 days).
    # Use a fresh device for the 3-day check to avoid the daily cap:
    tok2, device_id2 = _registered("sched2@example.com")
    r = _send(tok2, "US01", "第一封。")
    assert r.status_code == 201
    with patch("app.replies.generate_reply_text", return_value=fake_reply):
        r = client.post("/api/v1/letters/process-due", json={}, headers=_auth(tok2))
        assert r.json()["replied"] == 1
    # second user letter needs a new day: shift its created date back 1 day in DB
    conn = sqlite3.connect(str(database.settings.DB_PATH))
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    conn.execute(
        "UPDATE letters SET created_at = ? WHERE device_id = ? AND direction = 'user'"
        " AND id = (SELECT MAX(id) FROM letters WHERE device_id = ? AND direction = 'user')",
        (yesterday + "T00:00:00", device_id2, device_id2),
    )
    conn.commit()
    conn.close()
    r = _send(tok2, "US01", "第二封，想继续聊。")
    assert r.status_code == 201, r.text
    assert r.json()["is_first"] is False
    assert r.json()["reply_due_at"][:10] >= (date.today() + timedelta(days=2)).isoformat()  # free +3d timestamp
    with patch("app.replies.generate_reply_text", return_value=fake_reply):
        r = client.post("/api/v1/letters/process-due", json={}, headers=_auth(tok2))
        assert r.json()["replied"] == 0  # not due yet
        # a client-supplied future date must NOT pull the reply early
        r = client.post(
            "/api/v1/letters/process-due",
            json={"date": (date.today() + timedelta(days=3)).isoformat()},
            headers=_auth(tok2),
        )
        assert r.json()["replied"] == 0  # clamped to now: still not due
        # simulate day +3 by backdating the due moment in the DB
        conn = sqlite3.connect(str(database.settings.DB_PATH))
        conn.execute(
            "UPDATE letters SET reply_due_at = ? WHERE device_id = ?"
            " AND direction = 'user' AND status = 'in_transit'",
            ((date.today() - timedelta(days=1)).isoformat(), device_id2),
        )
        conn.commit()
        conn.close()
        r = client.post("/api/v1/letters/process-due", json={}, headers=_auth(tok2))
        assert r.json()["replied"] == 1  # due moment reached


def test_process_due_without_llm_queues_never_fakes():
    tok, _device_id = _registered("nollm@example.com")
    r = _send(tok, "US01", "你好，没有 LLM 的时候会怎样？")
    assert r.status_code == 201
    r = client.post("/api/v1/letters/process-due", json={}, headers=_auth(tok))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["replied"] == 0
    assert body["llm_unavailable"] is True
    assert body["details"][0]["status"] == "queued_no_llm"
    # letter is still in transit — no fake reply was stored
    r = client.get("/api/v1/letters?character_id=US01", headers=_auth(tok))
    assert len(r.json()) == 1
    assert r.json()[0]["status"] == "in_transit"


def test_member_reply_interval_is_1_day():
    from datetime import datetime, timezone

    from app.membership import reply_due_at

    now = datetime.now(timezone.utc)
    # first-letter delay is 0 under the test conftest
    assert reply_due_at(now, "free", True) == now
    assert reply_due_at(now, "free", False) == now + timedelta(days=3)
    assert reply_due_at(now, "member", False) == now + timedelta(days=1)
    assert reply_due_at(now, "premium", False) == now + timedelta(days=1)


# ---------- memory isolation per character ----------

def test_memory_isolation_between_characters():
    device_id = "isolation-device-001"
    _new_device(device_id)
    database.create_memory(device_id, "US01", "note", "ISOLATION-A-7f1c-只属于US01的记忆", importance=0.9)
    database.create_memory(device_id, "UK01", "note", "ISOLATION-B-3d8a-只属于UK01的记忆", importance=0.9)
    from app.context import build_reply_context

    ctx1 = build_reply_context(device_id, "US01")
    assert "ISOLATION-A-7f1c" in ctx1
    assert "ISOLATION-B-3d8a" not in ctx1
    ctx2 = build_reply_context(device_id, "UK01")
    assert "ISOLATION-B-3d8a" in ctx2
    assert "ISOLATION-A-7f1c" not in ctx2


def test_persona_stages_by_letter_count():
    from app import evolution

    assert evolution.stage_for(0) == "初识"
    assert evolution.stage_for(1) == "初识"
    assert evolution.stage_for(2) == "初识"
    assert evolution.stage_for(3) == "熟悉"
    assert evolution.stage_for(6) == "熟悉"
    assert evolution.stage_for(7) == "默契"
    assert evolution.stage_for(14) == "默契"
    assert evolution.stage_for(15) == "知己"
    assert evolution.stage_for(100) == "知己"

    device_id = "stage-device-001"
    database.get_or_create_device(device_id, birth_date="1990-01-01")
    p = database.get_persona(device_id, "US01")
    assert p["relationship_stage"] == "初识" and p["interaction_count"] == 0
    for _ in range(3):
        evolution.record_interaction(device_id, "US01", event="letter")
    p = database.get_persona(device_id, "US01")
    assert p["interaction_count"] == 3 and p["relationship_stage"] == "熟悉"


def test_fading_marks_old_unrecalled_memory_faded():
    from app import evolution
    from app.crypto import encrypt_text

    device_id = "fade-device-001"
    database.get_or_create_device(device_id, birth_date="1990-01-01")
    old = (date.today() - timedelta(days=70)).isoformat()
    conn = sqlite3.connect(str(database.settings.DB_PATH))
    conn.execute(
        "INSERT INTO memories (device_id, character_id, kind, text, importance, emotion,"
        " recall_count, last_recalled_at, faded, created_at, updated_at)"
        " VALUES (?, 'US01', 'note', ?, 0.12, NULL, 0, NULL, 0, ?, ?)",
        (device_id, encrypt_text("FADE-MARKER-4c1d-旧记忆"),
         old + "T00:00:00+00:00", old + "T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()
    result = evolution.apply_fading(device_id, "US01")
    assert result["faded"] == 1
    assert not any("FADE-MARKER-4c1d" in m["text"]
                   for m in database.list_memories(device_id, "US01"))
    assert any("FADE-MARKER-4c1d" in m["text"]
               for m in database.list_memories(device_id, "US01", include_faded=True))


# ---------- points / unlocks / referrals ----------

def test_points_login_once_per_day_and_thresholds():
    tok, device_id = _registered("points@example.com")
    assert database.points_balance(device_id) == 1  # login on registration
    r = client.post("/api/v1/auth/login", headers=_auth(tok))
    assert r.json()["points_awarded"] == 0  # already logged in today
    assert database.points_unlocks(0) == 0
    assert database.points_unlocks(99) == 0
    assert database.points_unlocks(100) == 1
    assert database.points_unlocks(299) == 1
    assert database.points_unlocks(300) == 2
    assert database.referral_unlocks(0) == 0
    assert database.referral_unlocks(1) == 1
    assert database.referral_unlocks(9) == 1
    assert database.referral_unlocks(10) == 2
    assert database.referral_unlocks(29) == 2
    assert database.referral_unlocks(30) == 3
    assert database.referral_unlocks(40) == 4
    assert database.referral_unlocks(50) == 5
    assert database.referral_unlocks(999) == 5  # capped at 5


def test_referral_counter_and_success_on_first_letter():
    inviter, inviter_id = _registered("referrer@example.com")
    referred, referred_id = _registered("referred@example.com")
    r = client.post("/api/v1/referrals",
                    json={"referred_device_id": referred_id},
                    headers=_auth(inviter))
    assert r.status_code == 201, r.text
    assert database.referral_count(inviter_id) == 0  # not yet successful
    r = _send(referred, "US01", "我是被邀请来的。")
    assert r.status_code == 201
    assert database.referral_count(inviter_id) == 1
    with pytest.raises(ValueError):
        database.record_referral(inviter_id, inviter_id)


def test_unlocks_entitlement_counts():
    device_id = "unlock-device-001"
    _new_device(device_id)
    # 100 points -> entitled to US02 (first in UNLOCK_ORDER), so
    # the unlock row is actually granted.
    for i in range(100):
        database.award_point(device_id, "write", ref_id=f"w{i}")
    assert database.points_balance(device_id) >= 100
    entitled = database.evaluate_unlocks(device_id)
    assert entitled == ["US02"]
    assert "US02" in database.unlocked_character_ids(device_id)
    r = client.get("/api/v1/unlocks", headers=_auth(_new_device("unlock-device-002")))
    # P2: 15 points tiers cover every locked pen pal.
    assert r.json()["thresholds"] == {
        "points": list(database.POINTS_UNLOCK_THRESHOLDS),
        "referrals": [1, 10, 30, 40, 50],
    }
    assert len(database.POINTS_UNLOCK_THRESHOLDS) == 15


# ---------- ending / reconnect / retention ----------

def test_end_reconnect_and_30_day_window():
    tok, device_id = _registered("end@example.com")
    r = _send(tok, "US01", "你好。")
    assert r.status_code == 201
    r = client.post("/api/v1/relationships/US01/end", headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ended"
    assert r.json()["reconnect_until"] == (date.today() + timedelta(days=30)).isoformat()
    # still listed inside the window
    r = client.get("/api/v1/relationships", headers=_auth(tok))
    assert any(x["character_id"] == "US01" and x["status"] == "ended" for x in r.json())
    # reconnect works inside the window, letters intact
    r = client.post("/api/v1/relationships/US01/reconnect", headers=_auth(tok))
    assert r.status_code == 200 and r.json()["status"] == "active"
    r = client.get("/api/v1/letters?character_id=US01", headers=_auth(tok))
    assert len(r.json()) == 1

    # simulate the window passing: relationship list hides it, thread is 410,
    # but the encrypted server data is RETAINED (soft delete only).
    database.end_relationship(device_id, "US01")
    conn = sqlite3.connect(str(database.settings.DB_PATH))
    past = (date.today() - timedelta(days=1)).isoformat()
    conn.execute(
        "UPDATE relationships SET reconnect_until = ? WHERE device_id = ? AND character_id = 'US01'",
        (past, device_id),
    )
    conn.commit()
    conn.close()
    r = client.get("/api/v1/relationships", headers=_auth(tok))
    assert not any(x["character_id"] == "US01" for x in r.json())
    r = client.get("/api/v1/letters?character_id=US01", headers=_auth(tok))
    assert r.status_code == 410
    r = client.post("/api/v1/relationships/US01/reconnect", headers=_auth(tok))
    assert r.status_code == 410
    # server-side retention: the letter row is still in the DB
    assert len(database.list_thread(device_id, "US01")) == 1


# ---------- encryption + admin privacy ----------

def test_encryption_at_rest():
    tok, _device_id = _registered("encrypt@example.com")
    marker = "ENCRYPT-MARKER-5b7e-信件内容"
    r = _send(tok, "US01", marker)
    assert r.status_code == 201
    conn = sqlite3.connect(str(database.settings.DB_PATH))
    rows = conn.execute("SELECT text FROM letters").fetchall()
    for (raw,) in rows:
        assert "ENCRYPT-MARKER" not in raw, "plaintext leaked in letters"
    conn.close()
    r = client.get("/api/v1/letters", headers=_auth(tok))
    assert marker in r.json()[0]["text"]
    key_path = Path(database.settings.DATA_DIR) / ".encryption.key"
    assert key_path.exists()
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600


ADMIN_PASSWORD = "test-admin-123"


def test_admin_auth_and_never_returns_user_text(monkeypatch):
    # First-time setup is gated by the one-time setup token
    # (prelaunch B); anonymous status must not reveal whether a
    # password is set.
    monkeypatch.setenv("PENPAL_ADMIN_SETUP_TOKEN", "test-setup-token-0123456789")
    c = TestClient(app)
    r = c.get("/api/v1/admin/status")
    assert r.status_code == 200
    assert r.json() == {"authenticated": False}
    r = c.get("/api/v1/admin/dashboard")
    assert r.status_code == 401
    r = c.post("/api/v1/admin/setup", json={
        "password": ADMIN_PASSWORD,
        "setup_token": "test-setup-token-0123456789"})
    assert r.status_code == 200, r.text
    r = c.post("/api/v1/admin/setup", json={
        "password": "another-one",
        "setup_token": "test-setup-token-0123456789"})
    assert r.status_code == 400
    r = c.get("/api/v1/admin/dashboard")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"devices", "letters", "user_letters", "replies",
                         "active_relationships", "dau_today", "characters", "violations",
                         "scheduler"}
    # user text never leaks through any admin endpoint
    tok = _new_device("privacy-device-001")
    marker = "PRIVACY-LETTER-88bb-信件原文"
    _send(tok, "US01", marker)
    for path in ("/api/v1/admin/dashboard", "/api/v1/admin/settings",
                 "/api/v1/admin/messages", "/api/v1/admin/activities"):
        r = c.get(path)
        assert r.status_code == 200, path
        blob = json.dumps(r.json(), ensure_ascii=False)
        assert marker not in blob, f"user text leaked in {path}"
    # settings: LLM provider validation, secrets masked
    r = c.post("/api/v1/admin/settings", json={"settings": {"llm.default_provider": "doubao"}})
    assert r.status_code == 400
    r = c.post("/api/v1/admin/settings", json={"settings": {"dashscope.api_key": "sk-test-123"}})
    assert r.status_code == 200 and r.json()["dashscope.api_key"] == "********"
    assert database.get_setting("dashscope.api_key") == "sk-test-123"
    r = c.post("/api/v1/admin/settings", json={"settings": {"dashscope.api_key": ""}})
    assert database.get_setting("dashscope.api_key") == ""
    # logout clears the session
    r = c.post("/api/v1/admin/logout")
    assert r.status_code == 200
    assert c.get("/api/v1/admin/dashboard").status_code == 401


def test_content_filter_blocks_partner_framing():
    from app.content_filter import validate_reply

    ok, problems = validate_reply("我是林澈，你好。最近工作还顺利吗？我想听听你的事。")
    assert ok, problems
    ok, problems = validate_reply("我是你的恋人，做我女朋友吧，我会一直陪着你。")
    assert not ok
    assert any("恋人" in p or "伴侣" in p or "romantic" in p for p in problems)
    ok, problems = validate_reply("字" * 2001)
    assert not ok
