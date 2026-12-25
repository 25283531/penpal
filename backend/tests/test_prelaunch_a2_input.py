"""Prelaunch A2 regression tests — concurrency / referral /
whitespace-padding trio.

1. Concurrent sends cannot bypass the outstanding-letter rule, the
   daily cap or the active-slot limit: checks + relationship +
   insert are one BEGIN IMMEDIATE transaction, backed by a partial
   unique index (one in-transit user letter per device/character).
2. Referral registration cannot be self-brushed with invented
   device ids: the referred device must exist, must not already be
   bound to an inviter, must not have written yet; daily cap per
   inviter; the response never echoes the inviter.
3. Whitespace padding cannot bypass the letter length caps: raw
   length (including whitespace) is capped in validate_user_letter
   and LetterIn, and request bodies are capped at 64KB.
"""
import os
import sqlite3
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-a2-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import database  # noqa: E402
from app.content_filter import MAX_RAW_CHARS, validate_user_letter  # noqa: E402
from app.main import LetterIn, app  # noqa: E402

database.init_db()
client = TestClient(app)


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _registered(email: str) -> tuple[str, str]:
    from app import email_auth

    token, code, _png = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": "password123",
        "birth_date": "1996-06-15", "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    return body["token"], body["device_id"]


def _anon_device(device_id: str) -> str:
    r = client.post("/api/v1/auth/device", json={"device_id": device_id})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _send(token: str, character_id: str, text: str = "你好，我是新来的笔友。"):
    return client.post(
        "/api/v1/letters",
        json={"character_id": character_id, "text": text},
        headers=_auth(token))


def _user_letter_count(device_id: str) -> int:
    with database.connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ?"
            " AND direction = 'user'", (device_id,)).fetchone()[0]


# ---------- 1. concurrency ----------

def test_concurrent_sends_free_user_only_one_succeeds():
    """10 threads, same free user, same character: exactly one 201,
    the rest 409/429 (never 500), exactly one letter stored."""
    tok, device_id = _registered("a2-concurrent-same@example.com")
    barrier = threading.Barrier(10)

    def attempt(_i):
        barrier.wait(timeout=30)
        with TestClient(app) as c:
            return c.post(
                "/api/v1/letters",
                json={"character_id": "US01",
                      "text": "你好，这是并发测试的一封信。"},
                headers=_auth(tok))

    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(attempt, range(10)))
    statuses = [r.status_code for r in responses]
    assert statuses.count(201) == 1, statuses
    assert all(s in (409, 429) for s in statuses if s != 201), statuses
    assert _user_letter_count(device_id) == 1
    assert database.outstanding_letter(device_id, "US01") is not None


def test_concurrent_sends_across_characters_daily_cap_holds():
    """10 threads across different default-unlocked characters: the
    per-user daily cap (free = 1) and slot limit still admit
    exactly one letter in total."""
    tok, device_id = _registered("a2-concurrent-multi@example.com")
    chars = ["US01", "UK01", "CA01", "AU01", "SG01", "AI01"]
    barrier = threading.Barrier(10)

    def attempt(i):
        barrier.wait(timeout=30)
        with TestClient(app) as c:
            return c.post(
                "/api/v1/letters",
                json={"character_id": chars[i % len(chars)],
                      "text": "你好，这是并发测试的一封信。"},
                headers=_auth(tok))

    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(attempt, range(10)))
    statuses = [r.status_code for r in responses]
    assert statuses.count(201) == 1, statuses
    assert all(s in (409, 429) for s in statuses if s != 201), statuses
    assert _user_letter_count(device_id) == 1


def test_concurrent_start_relationship_never_500s():
    """Concurrent starts of the same relationship are idempotent;
    concurrent starts of different relationships respect the slot
    limit exactly (one wins, the rest get the slot ValueError)."""
    device = "a2-rel-same-device"
    with ThreadPoolExecutor(max_workers=10) as pool:
        rels = list(pool.map(
            lambda _i: database.start_relationship(device, "US01", 1),
            range(10)))
    assert all(r["status"] == "active" for r in rels)
    with database.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM relationships WHERE device_id = ?",
            (device,)).fetchone()[0] == 1

    device2 = "a2-rel-slot-device"
    chars = ["US01", "UK01", "CA01", "AU01", "SG01",
             "AI01", "US02", "UK02", "CA02", "AU02"]

    def attempt(cid):
        try:
            database.start_relationship(device2, cid, 1)
            return "ok"
        except ValueError as e:
            assert "active character limit" in str(e)
            return "slot"

    with ThreadPoolExecutor(max_workers=10) as pool:
        outcomes = list(pool.map(attempt, chars))
    assert outcomes.count("ok") == 1, outcomes
    assert database.active_relationship_count(device2) == 1


def test_one_in_transit_partial_unique_index():
    """The index scopes to guard=1 rows (letters created through the
    atomic API send path): a second guarded in-transit letter for
    the same pair is refused by storage itself."""
    with database.connect() as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index'"
            " AND name = ?", (database.ONE_IN_TRANSIT_INDEX,)).fetchone()
    assert row is not None
    assert "WHERE" in row[0] and "in_transit" in row[0]
    assert "one_outstanding_guard" in row[0]
    device = "a2-index-device"
    letter, _is_first = database.create_user_letter_atomically(
        device, "US01", "第一封。",
        reply_due_at_first="2999-01-01", reply_due_at_repeat="2999-01-01",
        daily_send_cap=5, max_active_characters=5)
    assert letter["status"] == "in_transit"
    with database.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO letters (device_id, character_id, direction,"
                " text, status, one_outstanding_guard, created_at) VALUES"
                " (?, 'US01', 'user', 'x', 'in_transit', 1,"
                "  '2026-01-01 00:00:00')", (device,))
    # The atomic path itself rejects the second send cleanly (409
    # code, not an IntegrityError 500).
    with pytest.raises(database.LetterSendRejected) as excinfo:
        database.create_user_letter_atomically(
            device, "US01", "第二封。",
            reply_due_at_first="2999-01-01",
            reply_due_at_repeat="2999-01-01",
            daily_send_cap=5, max_active_characters=5)
    assert excinfo.value.code == "unanswered_letter"


def test_index_creation_tolerates_legacy_duplicates(tmp_path, monkeypatch):
    """A legacy DB with duplicate in-transit letters (guard=0): the
    index still creates, startup does not crash, and no user letter
    is deleted or rewritten to force it through."""
    monkeypatch.setattr(database.settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database.settings, "DB_PATH", tmp_path / "legacy.db")
    with database.connect() as conn:
        conn.executescript(database.SCHEMA)
        for text in ("旧信一", "旧信二"):
            conn.execute(
                "INSERT INTO letters (device_id, character_id, direction,"
                " text, status, created_at) VALUES"
                " ('legacy-dev', 'US01', 'user', ?, 'in_transit',"
                "  '2026-01-01 00:00:00')", (text,))
    assert database._ensure_one_in_transit_index() is True
    with database.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM letters").fetchone()[0] == 2


# ---------- 2. referral anti-self-brush ----------

def test_referral_nonexistent_device_rejected():
    inviter, inviter_id = _registered("a2-ref-invented@example.com")
    for i in range(5):
        r = client.post(
            "/api/v1/referrals",
            json={"referred_device_id": f"a2-invented-{i}"},
            headers=_auth(inviter))
        assert r.status_code == 404, r.text
        assert r.json()["code"] == "referral_device_not_found"
    assert database.referral_count(inviter_id) == 0
    with database.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM referrals WHERE inviter_device_id = ?",
            (inviter_id,)).fetchone()[0] == 0


def test_referral_normal_flow_no_inviter_echo_and_binding():
    inviter, inviter_id = _registered("a2-ref-inviter@example.com")
    _referred_tok, referred_id = _registered("a2-ref-referred@example.com")
    r = client.post("/api/v1/referrals",
                    json={"referred_device_id": referred_id},
                    headers=_auth(inviter))
    assert r.status_code == 201, r.text
    body = r.json()
    assert "inviter_device_id" not in body
    assert inviter_id not in r.text
    assert body["referred_device_id"] == referred_id
    assert body["successful"] == 0
    # Same inviter re-registering is idempotent (same row).
    r2 = client.post("/api/v1/referrals",
                     json={"referred_device_id": referred_id},
                     headers=_auth(inviter))
    assert r2.status_code == 201, r2.text
    assert r2.json()["id"] == body["id"]
    # A different inviter cannot claim the same device, and the
    # rejection does not reveal who invited them.
    other, _other_id = _registered("a2-ref-other@example.com")
    r3 = client.post("/api/v1/referrals",
                     json={"referred_device_id": referred_id},
                     headers=_auth(other))
    assert r3.status_code == 409, r3.text
    assert r3.json()["code"] == "referral_already_recorded"
    assert inviter_id not in r3.text
    # Self-referral stays refused.
    r4 = client.post("/api/v1/referrals",
                     json={"referred_device_id": inviter_id},
                     headers=_auth(inviter))
    assert r4.status_code == 400, r4.text
    assert r4.json()["code"] == "self_referral"


def test_referral_already_written_device_not_eligible():
    inviter, _inviter_id = _registered("a2-ref-late-inviter@example.com")
    referred_tok, referred_id = _registered("a2-ref-writer@example.com")
    assert _send(referred_tok, "US01").status_code == 201
    r = client.post("/api/v1/referrals",
                    json={"referred_device_id": referred_id},
                    headers=_auth(inviter))
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "referral_not_eligible"


def test_referral_daily_registration_cap():
    inviter, _inviter_id = _registered("a2-ref-cap@example.com")
    cap = database.REFERRAL_REGISTRATIONS_PER_DAY
    for i in range(cap):
        device_id = f"a2-ref-cap-dev-{i}"
        _anon_device(device_id)
        r = client.post("/api/v1/referrals",
                        json={"referred_device_id": device_id},
                        headers=_auth(inviter))
        assert r.status_code == 201, r.text
    _anon_device("a2-ref-cap-dev-over")
    r = client.post("/api/v1/referrals",
                    json={"referred_device_id": "a2-ref-cap-dev-over"},
                    headers=_auth(inviter))
    assert r.status_code == 429, r.text
    assert r.json()["code"] == "referral_daily_limit"
    # Idempotent re-registration does not consume the cap.
    r = client.post("/api/v1/referrals",
                    json={"referred_device_id": "a2-ref-cap-dev-0"},
                    headers=_auth(inviter))
    assert r.status_code == 201, r.text


def test_referral_merge_cannot_launder_self_referral():
    """Inviter records their own anonymous device, then merges it
    into themselves: the row must be dropped, never succeed."""
    inviter_id = "a2-merge-inviter"
    database.get_or_create_device(inviter_id, allow_unknown_age=True)
    database.get_or_create_device("a2-merge-anon", allow_unknown_age=True)
    database.record_referral(inviter_id, "a2-merge-anon")
    database.merge_device_data("a2-merge-anon", inviter_id,
                               retire_source=True)
    database.mark_referral_successful(inviter_id)
    assert database.referral_count(inviter_id) == 0
    with database.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM referrals"
            " WHERE inviter_device_id = referred_device_id"
        ).fetchone()[0] == 0


def test_referral_merge_into_established_writer_dropped():
    """Referred anonymous device merges into an account that has
    already written: eligibility is not laundered by the merge."""
    inviter_id = "a2-merge-inviter-2"
    database.get_or_create_device(inviter_id, allow_unknown_age=True)
    database.get_or_create_device("a2-merge-anon-2", allow_unknown_age=True)
    database.get_or_create_device("a2-merge-writer", allow_unknown_age=True)
    database.create_user_letter(
        "a2-merge-writer", "US01", "早就写过信了。", "2999-01-01", True)
    database.record_referral(inviter_id, "a2-merge-anon-2")
    database.merge_device_data("a2-merge-anon-2", "a2-merge-writer",
                               retire_source=True)
    database.mark_referral_successful("a2-merge-writer")
    assert database.referral_count(inviter_id) == 0


# ---------- 3. whitespace padding / body size ----------

def test_validate_user_letter_raw_length_cap():
    ok, problems = validate_user_letter(" " * 300_000)
    assert not ok and any("must be at most" in p for p in problems)
    ok, _ = validate_user_letter("你好。" + " " * 300_000)
    assert not ok
    ok, _ = validate_user_letter("你好。" + " " * (MAX_RAW_CHARS))
    assert not ok  # raw length past the cap even though content is short
    # Legitimate letters keep passing: max Chinese content with
    # spacing, and a long English letter (~1100 words).
    ok, problems = validate_user_letter("字 " * 2000)
    assert ok, problems
    ok, problems = validate_user_letter("I " + "word " * 1100)
    assert ok, problems
    # Non-whitespace caps are unchanged.
    assert not validate_user_letter("字" * 2001)[0]
    assert validate_user_letter("字" * 2000)[0]


def test_letter_in_schema_raw_max_length():
    with pytest.raises(ValidationError):
        LetterIn(character_id="US01", text=" " * (MAX_RAW_CHARS + 1))
    LetterIn(character_id="US01", text="你好。")


def test_whitespace_padding_rejected_via_api():
    tok, device_id = _registered("a2-padding@example.com")
    # 300k spaces: refused by the 64KB body cap before validation.
    r = _send(tok, "US01", " " * 300_000)
    assert r.status_code == 413, r.text[:200]
    assert r.json()["code"] == "request_too_large"
    # Padding past the raw cap but under the body cap: schema 422.
    r = _send(tok, "US01", "你好。" + " " * 9000)
    assert r.status_code == 422, r.text[:200]
    assert _user_letter_count(device_id) == 0
    # Modest formatting whitespace is still a normal letter.
    r = _send(tok, "US01", "你好。\n\n" + " " * 100)
    assert r.status_code == 201, r.text
    assert _user_letter_count(device_id) == 1


def test_request_body_cap_chunked_and_normal_requests_pass():
    tok, _device_id = _registered("a2-body-cap@example.com")
    # Chunked body with no Content-Length is capped on streamed bytes.
    r = client.post(
        "/api/v1/letters",
        content=(chunk for chunk in (b"x" * 40_000, b"y" * 40_000)),
        headers={**_auth(tok), "Content-Type": "application/json"})
    assert r.status_code == 413, r.text[:200]
    assert r.json()["code"] == "request_too_large"
    # Ordinary requests are unaffected.
    r = client.get("/api/v1/characters", headers=_auth(tok))
    assert r.status_code == 200, r.text
    r = _send(tok, "US01", "你好，这是一封正常的信。")
    assert r.status_code == 201, r.text
