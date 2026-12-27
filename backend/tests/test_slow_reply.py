"""Slow-letter reply timing: account first reply within
~1 minute; later letters free +3 days / member +1 day from each
letter's arrival; a
client-supplied future date cannot pull a reply early."""
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-slow-reply-test-")
os.environ["JWT_SECRET"] = "test-secret"
for k in ("DASHSCOPE_API_KEY", "HUNYUAN_API_KEY", "SILICONFLOW_API_KEY",
          "ZHIPU_API_KEY", "GENERIC_LLM_API_KEY"):
    os.environ.pop(k, None)

from fastapi.testclient import TestClient  # noqa: E402

from app import database, email_auth  # noqa: E402
from app.main import app  # noqa: E402
from app.membership import reply_due_at  # noqa: E402

database.init_db()
client = TestClient(app)
FAKE = "我是 Maggie，谢谢你的来信，慢慢聊。"


def _registered(email):
    token, code, _ = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": "password123",
        "birth_date": "1996-06-15", "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    return r.json()["token"], r.json()["device_id"]


def _auth(tok):
    return {"Authorization": f"Bearer {tok}"}


def test_first_reply_delay_within_one_minute_unit(monkeypatch):
    monkeypatch.delenv("PENPAL_FIRST_REPLY_DELAY_SECONDS", raising=False)
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    assert reply_due_at(now, "free", True) == now + timedelta(seconds=30)
    assert reply_due_at(now, "member", True) == now + timedelta(seconds=30)
    assert reply_due_at(now, "free", False) == now + timedelta(days=3)
    assert reply_due_at(now, "member", False) == now + timedelta(days=1)
    assert reply_due_at(now, "premium", False) == now + timedelta(days=1)


def test_first_letter_due_within_one_minute(monkeypatch):
    monkeypatch.delenv("PENPAL_FIRST_REPLY_DELAY_SECONDS", raising=False)
    tok, device_id = _registered("slow1@example.com")
    r = client.post("/api/v1/letters",
                    json={"character_id": "US01", "text": "你好，第一封信。"},
                    headers=_auth(tok))
    assert r.status_code == 201, r.text
    due = datetime.fromisoformat(r.json()["reply_due_at"])
    delta = due - datetime.now(timezone.utc)
    assert timedelta(0) < delta <= timedelta(minutes=1)

    with patch("app.replies.generate_reply_text", return_value=FAKE):
        # immediate trigger: nothing due, no reply generated
        r = client.post("/api/v1/letters/process-due", json={}, headers=_auth(tok))
        assert r.json()["replied"] == 0
        # future-date cheat is clamped to now
        future = (datetime.now(timezone.utc) + timedelta(days=7)).date().isoformat()
        r = client.post("/api/v1/letters/process-due",
                        json={"date": future}, headers=_auth(tok))
        assert r.json()["replied"] == 0
    thread = client.get("/api/v1/letters?character_id=US01",
                        headers=_auth(tok)).json()
    assert len(thread) == 1 and thread[0]["status"] == "in_transit"

    # simulate the minute passing: reply now generates and is visible
    conn = sqlite3.connect(str(database.settings.DB_PATH))
    conn.execute(
        "UPDATE letters SET reply_due_at = ? WHERE device_id = ?"
        " AND direction = 'user' AND status = 'in_transit'",
        ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
         device_id))
    conn.commit()
    conn.close()
    with patch("app.replies.generate_reply_text", return_value=FAKE):
        r = client.post("/api/v1/letters/process-due", json={}, headers=_auth(tok))
        assert r.json()["replied"] == 1
    thread = client.get("/api/v1/letters?character_id=US01",
                        headers=_auth(tok)).json()
    assert len(thread) == 2 and thread[1]["direction"] == "ai"
