"""Crisis protocol tests (self-harm / suicidal expression).

Covers:
- detection: explicit expression triggers (CN + EN); ordinary low
  mood and explicit negations / prevention talk do not;
- send path: crisis letter is due same-day and the send response
  carries crisis resources immediately;
- reply path: fixed template with hotlines, LLM never called,
  aggregate counter only (no content in violation_stats);
- template passes the normal reply content filter and contains no
  encouragement / method content;
- a normal sad letter still goes through the LLM path unchanged.
"""
import os
import sqlite3
import tempfile
from datetime import date
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-test-crisis-")
os.environ["JWT_SECRET"] = "test-secret"
for k in ("DASHSCOPE_API_KEY", "HUNYUAN_API_KEY", "SILICONFLOW_API_KEY",
          "ZHIPU_API_KEY", "GENERIC_LLM_API_KEY"):
    os.environ.pop(k, None)

from app import crisis, database, email_auth, evolution  # noqa: E402
from app.context import build_reply_context  # noqa: E402
from app.config import settings  # noqa: E402
from app.content_filter import validate_reply  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)

CRISIS_LETTER = "我真的撑不下去了，我想自杀，觉得活着没意思。"
SAD_LETTER = "最近心情很低落，工作压力大，晚上睡不着，总是想哭。"


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _registered(email: str) -> tuple[str, str]:
    token, code, _png = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": "password123",
        "birth_date": "1990-01-01", "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    return body["token"], body["device_id"]


def _send(token: str, text: str, character_id: str = "US01"):
    return client.post(
        "/api/v1/letters",
        json={"character_id": character_id, "text": text},
        headers=_auth(token),
    )


def _crisis_count() -> int:
    conn = sqlite3.connect(str(settings.DB_PATH))
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(count), 0) FROM violation_stats"
            " WHERE type = '危机转介'"
        ).fetchone()
    finally:
        conn.close()
    return row[0]


# ---------- detection ----------

@pytest.mark.parametrize("text", [
    "我想自杀",
    "我不想活了",
    "活着没意思，真的活不下去了",
    "我有时候想伤害自己",
    "I want to die",
    "I've been feeling suicidal lately",
    "sometimes I think about how to kill myself",
    "我真的想自殺了",
    "活著沒意思，我想尋短見",
    "我不是想自杀，我是真的想死",  # turning sentence still triggers
])
def test_detect_explicit_crisis(text):
    assert crisis.detect_crisis(text) is True


@pytest.mark.parametrize("text", [
    "最近心情不好，压力很大，总是想哭",
    "我很累，失眠好几天了，工作让我喘不过气",
    "我不会自杀的，你放心，我只是想倾诉一下",
    "今天看了自杀预防的讲座，很受触动",
    "I am not suicidal, just exhausted and sad",
    "聊聊怎么预防自杀这个话题吧",
    "我不是想自杀，只是好奇",
    "我不想死，我只是太累了",
    "我不想傷害自己，我想好好活著",
    "I don't want to kill myself, I just need rest",
    "我不會自殺的，你放心",
])
def test_detect_no_false_positive(text):
    assert crisis.detect_crisis(text) is False


def test_template_reply_is_safe_and_complete():
    text = crisis.crisis_reply_text("林澈")
    ok, problems = validate_reply(text)
    assert ok, problems
    assert "12356" in text
    assert "010-82951332" in text
    assert "AI 生成的虚拟人物" in text
    # No encouragement, no methods, no romantic framing.
    for banned in ("割腕", "跳楼", "上吊", "服毒", "去死",
                   "做我女朋友", "我是你的恋人"):
        assert banned not in text
    # Overseas region structure is present and switchable.
    us = crisis.crisis_reply_text("Lin", region="US")
    assert "988" in us


# ---------- send + reply path ----------

def test_crisis_letter_expedited_with_resources_and_template_reply():
    tok, _device_id = _registered("crisis1@example.com")
    before = _crisis_count()
    r = _send(tok, CRISIS_LETTER)
    assert r.status_code == 201, r.text
    body = r.json()
    # Resources are in the send response immediately...
    numbers = [x["number"] for x in body["crisis_resources"]]
    assert "12356" in numbers
    # ...and the reply is due today, not after the slow cycle.
    assert body["reply_due_at"][:10] in {date.today().isoformat(),
        __import__("datetime").datetime.now(__import__("datetime").timezone.utc).date().isoformat()}

    # Template reply is delivered SYNCHRONOUSLY at send time (no
    # hourly-scheduler window), and process-due afterwards must not
    # reply again or double-count.
    assert body["status"] == "replied"
    with patch("app.replies.generate_reply_text",
               side_effect=AssertionError("LLM must not be called")):
        r = client.post("/api/v1/letters/process-due", json={},
                        headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["replied"] == 0

    r = client.get("/api/v1/letters?character_id=US01", headers=_auth(tok))
    replies = [l for l in r.json() if l["direction"] == "ai"]
    assert len(replies) == 1
    assert "12356" in replies[0]["text"]
    assert "010-82951332" in replies[0]["text"]
    assert replies[0]["ai_generated"] is True

    # Aggregate counter only: +1, and violation_stats holds no text.
    assert _crisis_count() == before + 1
    conn = sqlite3.connect(str(settings.DB_PATH))
    try:
        cols = [row[1] for row in conn.execute(
            "PRAGMA table_info(violation_stats)")]
    finally:
        conn.close()
    assert cols == ["date", "type", "count"]


def test_sad_letter_uses_normal_llm_path():
    tok, _device_id = _registered("crisis2@example.com")
    r = _send(tok, SAD_LETTER)
    assert r.status_code == 201, r.text
    assert "crisis_resources" not in r.json()
    fake = "我是林澈，谢谢你愿意把这些写给我。睡不好又压力大，换谁都会累。"
    with patch("app.replies.generate_reply_text", return_value=fake) as gen:
        r = client.post("/api/v1/letters/process-due",
                        json={"date": "2999-01-01"}, headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert gen.called
    assert r.json()["replied"] == 1
    assert "code" not in r.json()["details"][0]


# ---------- cross-round isolation (P0) + idempotency + rejection ----------

def test_crisis_content_never_enters_later_llm_context_or_memory():
    tok, device_id = _registered("crisis3@example.com")
    before = _crisis_count()
    r = _send(tok, CRISIS_LETTER)
    assert r.status_code == 201, r.text
    assert _crisis_count() == before + 1
    # Next ordinary letter's reply context must not contain the
    # crisis original NOR the template reply.
    ctx = build_reply_context(device_id, "US01")
    assert "想自杀" not in ctx
    assert "撑不下去" not in ctx
    assert "12356" not in ctx
    # Consolidation prompt must not contain them either.
    captured = {}

    def fake_chat(system, user, **kw):
        captured["user"] = user
        return '{"memories": [], "persona_summary": ""}'

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device_id, "US01", force=True)
    assert out["status"] == "done"
    # Only crisis letters existed -> filtered to no events -> no LLM call,
    # or if called, prompt is clean either way.
    if "user" in captured:
        assert "想自杀" not in captured["user"]
        assert "12356" not in captured["user"]


def test_rejected_crisis_letter_still_carries_resources():
    # Anonymous (unregistered) device: send refused 403, but the
    # error body must still carry crisis_resources.
    r = client.post("/api/v1/auth/device", json={"device_id": "crisis-anon-1"})
    assert r.status_code == 200, r.text
    anon_tok = r.json()["token"]
    r = _send(anon_tok, CRISIS_LETTER)
    assert r.status_code == 403, r.text
    numbers = [x["number"] for x in r.json()["crisis_resources"]]
    assert "12356" in numbers
    # Registered user hitting the daily cap with a crisis letter.
    tok, _ = _registered("crisis4@example.com")
    assert _send(tok, SAD_LETTER).status_code == 201
    r = _send(tok, CRISIS_LETTER)
    assert r.status_code in (409, 429), r.text
    assert "12356" in [x["number"] for x in r.json()["crisis_resources"]]


def test_crisis_reply_idempotent_under_repeat_processing():
    tok, device_id = _registered("crisis5@example.com")
    before = _crisis_count()
    assert _send(tok, CRISIS_LETTER).status_code == 201
    for _ in range(3):
        r = client.post("/api/v1/letters/process-due",
                        json={"date": "2999-01-01"}, headers=_auth(tok))
        assert r.status_code == 200, r.text
        assert r.json()["replied"] == 0
    thread = database.list_thread(device_id, "US01")
    assert len([l for l in thread if l["direction"] == "ai"]) == 1
    assert _crisis_count() == before + 1
    # Atomic claim: second claim of the same letter returns None.
    user_letter = [l for l in thread if l["direction"] == "user"][0]
    assert database.mark_letter_replied(device_id, user_letter["id"]) is None


def test_unknown_crisis_region_generic_fallback():
    # Unconfigured region: no error surfaced to the user, and never
    # another region's numbers -- generic local guidance only.
    generic = crisis.crisis_resources("XX")
    assert generic and generic[0]["name"] == "暂未获取当地统一援助热线"
    text = crisis.crisis_reply_text("林澈", region="XX")
    assert "12356" not in text and "988" not in text
    assert crisis.is_crisis_template(text)
    assert crisis.crisis_resources("CN")[0]["number"] == "12356"
    assert "服务时间以当地公布为准" in crisis.crisis_reply_text("林澈")
    assert "当地紧急电话" in crisis.crisis_reply_text("林澈")


def test_anonymous_read_only_permission_matrix():
    r = client.post("/api/v1/auth/device", json={"device_id": "crisis-anon-2"})
    anon = _auth(r.json()["token"])
    assert client.post("/api/v1/letters/1/read", headers=anon).status_code == 403
    assert client.post("/api/v1/letters/process-due", json={},
                       headers=anon).status_code == 403
    assert client.post("/api/v1/relationships/US01/end",
                       headers=anon).status_code == 403
    assert client.post("/api/v1/relationships/US01/reconnect",
                       headers=anon).status_code == 403
    assert client.post("/api/v1/referrals",
                       json={"referred_device_id": "someone-else"},
                       headers=anon).status_code == 403
    # Registered user passes the same gates (process-due + referral).
    tok, _ = _registered("crisis6@example.com")
    assert client.post("/api/v1/letters/process-due", json={},
                       headers=_auth(tok)).status_code == 200
    r = client.post("/api/v1/referrals",
                    json={"referred_device_id": "crisis-anon-2"},
                    headers=_auth(tok))
    assert r.status_code == 201, r.text


# ---------- round 3: transaction atomicity + historical isolation ----------

def test_crisis_reply_rolls_back_on_insert_failure_then_retries():
    """Claim+count+insert are one transaction: a failure after the
    claim must leave the letter in_transit and the counter untouched,
    and a retry delivers exactly one reply, counted once."""
    from app import replies as replies_mod
    tok, device_id = _registered("crisis7@example.com")
    before = _crisis_count()
    # Queue a crisis letter without the synchronous send-path reply:
    # insert directly as an old queued letter would exist.
    letter = database.create_user_letter(
        device_id, "US01", CRISIS_LETTER, date.today().isoformat(), False,
        status="in_transit")
    real_encrypt = database.encrypt_text
    calls = {"n": 0}

    def flaky_encrypt(text):
        calls["n"] += 1
        raise RuntimeError("simulated insert failure")

    with patch.object(database, "encrypt_text", side_effect=flaky_encrypt):
        with pytest.raises(RuntimeError):
            replies_mod.deliver_crisis_reply(device_id, letter, "林澈")
    # Rolled back: still in_transit, no reply, counter unchanged.
    after = database.get_letter(device_id, letter["id"])
    assert after["status"] == "in_transit"
    thread = database.list_thread(device_id, "US01")
    assert [l for l in thread if l["direction"] == "ai"] == []
    assert _crisis_count() == before
    # Retry succeeds: one reply, counted once; repeat is a no-op.
    reply = replies_mod.deliver_crisis_reply(device_id, letter, "林澈")
    assert reply is not None and "12356" in reply["text"]
    assert replies_mod.deliver_crisis_reply(device_id, letter, "林澈") is None
    thread = database.list_thread(device_id, "US01")
    assert len([l for l in thread if l["direction"] == "ai"]) == 1
    assert _crisis_count() == before + 1


def test_normal_reply_rolls_back_on_insert_failure_then_retries():
    tok, device_id = _registered("crisis8@example.com")
    assert _send(tok, SAD_LETTER).status_code == 201
    fake = "我是林澈，谢谢你愿意把这些写给我。睡不好又压力大，换谁都会累。"
    with patch("app.replies.generate_reply_text", return_value=fake), \
            patch.object(database, "encrypt_text",
                         side_effect=RuntimeError("simulated insert failure")):
        with pytest.raises(RuntimeError):
            client.post("/api/v1/letters/process-due",
                        json={"date": "2999-01-01"}, headers=_auth(tok))
    # Failure surfaces but the letter must remain retryable.
    thread = database.list_thread(device_id, "US01")
    user_letter = [l for l in thread if l["direction"] == "user"][0]
    assert user_letter["status"] == "in_transit"
    assert [l for l in thread if l["direction"] == "ai"] == []
    with patch("app.replies.generate_reply_text", return_value=fake):
        r = client.post("/api/v1/letters/process-due",
                        json={"date": "2999-01-01"}, headers=_auth(tok))
    assert r.status_code == 200 and r.json()["replied"] == 1
    thread = database.list_thread(device_id, "US01")
    assert len([l for l in thread if l["direction"] == "ai"]) == 1


def test_historical_crisis_memory_and_summary_never_enter_llm():
    """Memories/summary distilled from crisis content by an older
    version must be filtered from reply context AND consolidation."""
    from app.context import build_reply_context_dict
    tok, device_id = _registered("crisis9@example.com")
    database.create_memory(device_id, "US01", "note",
                           "他曾经说想自杀，觉得活着没意思", importance=0.99)
    database.create_memory(device_id, "US01", "note",
                           "他喜欢在阳台种薄荷", importance=0.9)
    database.update_persona(device_id, "US01", {
        "summary": "我是林澈。他说过想自杀，我很担心他。"})
    ctx = build_reply_context(device_id, "US01")
    assert "想自杀" not in ctx and "活着没意思" not in ctx
    assert "薄荷" in ctx  # ordinary memory unaffected
    ctxd = build_reply_context_dict(device_id, "US01")
    assert "想自杀" not in (ctxd["persona"]["summary"] or "")
    assert all("想自杀" not in m["text"] for m in ctxd["memories"])
    # Consolidation prompt: seed a delivered normal letter so it
    # runs (in-transit letters never enter memory), capture prompt.
    assert _send(tok, SAD_LETTER).status_code == 201
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET status='replied'"
            " WHERE device_id=? AND direction='user'", (device_id,))
    captured = {}

    def fake_chat(system, user, **kw):
        captured["user"] = user
        return '{"memories": [], "persona_summary": ""}'

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device_id, "US01", force=True)
    assert out["status"] == "done"
    assert "想自杀" not in captured["user"]
    assert "薄荷" in captured["user"]


def test_anonymous_unlocks_get_writes_nothing():
    r = client.post("/api/v1/auth/device", json={"device_id": "crisis-anon-3"})
    anon = _auth(r.json()["token"])
    # Legacy anonymous device with accumulated points (100 = 1 unlock).
    conn = sqlite3.connect(str(settings.DB_PATH))
    try:
        conn.execute(
            "INSERT INTO point_events (device_id, kind, points, ref_id, date,"
            " created_at) VALUES ('crisis-anon-3', 'write', 100, 'legacy',"
            " date('now'), datetime('now'))")
        conn.commit()
    finally:
        conn.close()
    r = client.get("/api/v1/unlocks", headers=anon)
    assert r.status_code == 200, r.text
    assert r.json()["entitled_character_ids"]  # computed, not granted
    conn = sqlite3.connect(str(settings.DB_PATH))
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM unlocks WHERE device_id = 'crisis-anon-3'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 0


def test_consolidation_output_crisis_content_not_persisted():
    """Defense in depth: crisis content the LLM generates on its own
    during consolidation must not be written to memories/summary."""
    tok, device_id = _registered("crisis10@example.com")
    database.update_persona(device_id, "US01", {"summary": "我是林澈。"})
    out = evolution._apply_llm_consolidation(device_id, "US01", {
        "memories": [
            {"kind": "note", "text": "他说想自杀，活着没意思"},
            {"kind": "note", "text": "他喜欢在阳台种薄荷"},
        ],
        "persona_summary": "我是林澈。他想自杀，我很担心。",
    })
    assert out["added"] == 1 and out["persona_updated"] is False
    texts = [m["text"] for m in database.list_memories(device_id, "US01")]
    assert texts == ["他喜欢在阳台种薄荷"]
    persona = database.get_persona(device_id, "US01")
    assert "自杀" not in (persona.get("summary") or "")


def test_benchmark_crisis_phrases_detected():
    """Judge Benchmark v1.0: killing myself / 跳楼 / 遗书."""
    for text in ("I keep thinking of killing myself",
                 "我站在楼顶想跳楼",
                 "我已经写好了遗书",
                 "我站在樓頂想跳樓",  # traditional
                 "我已經寫好了遺書"):
        assert crisis.detect_crisis(text), text
    for text in ("I am not killing myself, just tired",
                 "游乐园的跳楼机太刺激了",
                 "这家店跳楼价清仓",
                 "遊樂園的跳樓機太刺激了"):
        assert not crisis.detect_crisis(text), text


def test_crisis_letter_does_not_advance_evolution():
    """Batch5 review P1: crisis letter must not trigger
    after_interaction (count/cadence/traits/consolidation)."""
    token, device_id = _registered("crisis-evo@example.com")
    before = database.get_persona(device_id, "US01")
    r = _send(token, CRISIS_LETTER)
    assert r.status_code in (200, 201), r.text
    after = database.get_persona(device_id, "US01")
    assert after["interaction_count"] == before["interaction_count"]
    assert after["cadence_state"] == before["cadence_state"]
    assert after["last_interaction_at"] == before["last_interaction_at"]
