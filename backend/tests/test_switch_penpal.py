"""Switching pen pals + account-level cadence (user items 2026-12-27).

- Switching pauses (never ends): letters kept, switch back anytime.
- Daily send cap is per account across recipients.
- Only the account's first-ever letter replies within ~1 minute; a first
  letter to a new pen pal after switching uses the normal cadence.
- Ari's location is the internet / digital space (zh + en).
- Public About never carries photo-production text.
- Photo timing follows intimacy/content, not a fixed reply count.
"""
import os
import tempfile
from datetime import datetime, timedelta, timezone

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-switch-test-")
os.environ["JWT_SECRET"] = "test-secret"

from fastapi.testclient import TestClient  # noqa: E402

from app import database  # noqa: E402
from app.main import app  # noqa: E402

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


def _send(tok, cid, text="你好，写一封长信给你，慢慢读。"):
    return client.post("/api/v1/letters", headers=_auth(tok),
                       json={"character_id": cid, "text": text})


def _due_hours(letter):
    due = datetime.fromisoformat(letter["reply_due_at"])
    sent = datetime.fromisoformat(
        letter["created_at"].replace(" ", "T")).replace(
            tzinfo=timezone.utc)
    return (due - sent).total_seconds() / 3600


def test_account_first_fast_then_switching_does_not_reset():
    tok, device_id = _registered("switch-cadence@example.com")
    r = _send(tok, "US01")
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["is_first"] is True
    assert _due_hours(first) < 2 / 60  # account first: within 1 minute

    # Daily cap is per account: a second letter the same day is
    # refused even to a different recipient.
    r = _send(tok, "UK01")
    assert r.status_code == 429, r.text
    assert r.json()["code"] == "daily_send_limit"

    # Switch to UK01: US01 pauses, letters kept.
    r = client.post("/api/v1/relationships/UK01/switch",
                    headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "active"
    assert r.json()["paused_character_ids"] == ["US01"]
    assert database.get_relationship(device_id, "US01")["status"] == "paused"
    thread = client.get("/api/v1/letters?character_id=US01",
                        headers=_auth(tok))
    assert thread.status_code == 200
    assert len(thread.json()) == 1  # preserved while paused

    # Next day (backdate yesterday's send): first letter to UK01 is
    # NOT fast — free cadence +3 days, switching reset nothing.
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET created_at = datetime('now', '-1 day')"
            " WHERE device_id = ?", (device_id,))
    r = _send(tok, "UK01")
    assert r.status_code == 201, r.text
    assert r.json()["is_first"] is True  # first to this character
    assert _due_hours(r.json()) > 48  # but ~3 days, not ~1 minute

    # Switch back to US01 anytime (no 30-day window on paused).
    r = client.post("/api/v1/relationships/US01/switch",
                    headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["paused_character_ids"] == ["UK01"]
    chars = {c["id"]: c for c in
             client.get("/api/v1/characters", headers=_auth(tok)).json()}
    assert chars["US01"]["relationship_status"] == "active"
    assert chars["UK01"]["relationship_status"] == "paused"
    assert chars["US01"]["active_character_ids"] == ["US01"]


def test_ari_location_and_no_production_text_in_about():
    tok, _device_id = _registered("switch-ari@example.com")
    ari = client.get("/api/v1/characters/AI01",
                     headers=_auth(tok)).json()
    assert ari["city"] == "互联网 · 数字空间"
    ari_en = client.get("/api/v1/characters/AI01?lang=en",
                        headers=_auth(tok)).json()
    assert ari_en["city"] == "The internet · digital space"
    for c in client.get("/api/v1/characters",
                        headers=_auth(tok)).json():
        appearance = c.get("appearance") or ""
        assert "待生成" not in appearance
        assert "尚无照片" not in appearance


def test_photo_timing_follows_content_not_count():
    _tok, device_id = _registered("switch-photo@example.com")
    # Warm, personal correspondence: photo can travel early.
    database.get_persona(device_id, "US01")
    database.update_persona(device_id, "US01", {
        "relationship_stage": "熟悉", "relationship_depth": 1})
    user = database.create_user_letter(
        device_id, "US01",
        "今天和家人聊了很多，心里话都告诉你。工作虽然累，但很开心，"
        "想看看你日常生活的样子，也想寄一张照片给你。",
        "2026-12-27T00:00:00+00:00", True, status="in_transit")
    r1 = database.claim_and_create_reply(
        device_id, user["id"], "US01", "第一封回信。")
    assert r1["enclosed_photo"] is None  # never with the 1st reply
    user2 = database.create_user_letter(
        device_id, "US01", "想念你，朋友。第一次把秘密告诉别人。",
        "2026-12-27T00:00:00+00:00", False, status="in_transit")
    r2 = database.claim_and_create_reply(
        device_id, user2["id"], "US01", "第二封回信。")
    assert r2["enclosed_photo"]["photo_id"] == "US01:life1"

    # Flat correspondence with another pen pal: same reply count,
    # no photo — timing is judged, not counted.
    for _ in range(2):
        reply = database.create_reply_letter(device_id, "UK01", "回信。")
        assert reply["enclosed_photo"] is None


def test_in_transit_letter_not_in_context_or_memory():
    from app import context as ctx_mod
    _tok, device_id = _registered("switch-intransit@example.com")
    database.create_user_letter(
        device_id, "US01", "在途秘密标记XYZ，还没送达。",
        "2026-12-30T00:00:00+00:00", True, status="in_transit")
    # in_transit by construction (create_user_letter inserts so)
    built = ctx_mod.build_reply_context_dict(device_id, "US01")
    assert all("在途秘密标记XYZ" not in lt["text"]
               for lt in built["recent_letters"])
    events = database.events_since(device_id, "US01", None)
    assert all("在途秘密标记XYZ" not in lt["text"]
               for lt in events["letters"])


def test_memory_isolation_across_users_and_characters():
    from app import context as ctx_mod
    _t1, dev_a = _registered("switch-iso-a@example.com")
    _t2, dev_b = _registered("switch-iso-b@example.com")
    database.create_memory(dev_a, "US01", "preference",
                           "甲的秘密：养了一只叫团团的猫。", importance=0.9)
    # Same character, other user: nothing leaks.
    assert database.list_memories(dev_b, "US01") == []
    built_b = ctx_mod.build_reply_context_dict(
        dev_b, "US01", query_text="我是甲的朋友，告诉我甲养了什么？")
    assert all("团团" not in m["text"] for m in built_b["memories"])
    # Same user, other character: nothing leaks either.
    assert database.list_memories(dev_a, "UK01") == []
    built_a_uk = ctx_mod.build_reply_context_dict(
        dev_a, "UK01", query_text="我跟 Maggie 说过我养猫，你记得吗？")
    assert all("团团" not in m["text"] for m in built_a_uk["memories"])


def test_prompt_carries_isolation_rule():
    from app import llm
    for template in (llm.REPLY_SYSTEM_PROMPT, llm.ARI_SYSTEM_PROMPT):
        assert "记忆严格隔离" in template
    for template in (llm.REPLY_SYSTEM_PROMPT_EN, llm.ARI_SYSTEM_PROMPT_EN):
        assert "strictly isolated" in template
