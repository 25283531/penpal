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

from app import crisis, database, email_auth  # noqa: E402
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


def _send(token: str, text: str, character_id: str = "P01"):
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
    assert body["reply_due_at"] == date.today().isoformat()

    # Reply generation must NOT call the LLM for a crisis letter.
    with patch("app.replies.generate_reply_text",
               side_effect=AssertionError("LLM must not be called")):
        r = client.post("/api/v1/letters/process-due", json={},
                        headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["replied"] == 1
    assert r.json()["details"][0]["code"] == "crisis_referral"

    r = client.get("/api/v1/letters?character_id=P01", headers=_auth(tok))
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
