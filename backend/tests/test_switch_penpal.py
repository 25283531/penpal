"""Switching pen pals + account-level cadence (user items 2026-12-27).

- Switching pauses (never ends): letters kept, switch back anytime.
- Daily send cap is per account across recipients.
- Only the account's first-ever letter replies within ~1 minute; a first
  letter to a new pen pal after switching uses the normal cadence.
- Ari's location is the internet / digital space (zh + en).
- Public About never carries photo-production text.
- Photo timing follows intimacy/content, not a fixed reply count.
"""
import hashlib
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-switch-test-")
os.environ["JWT_SECRET"] = "test-secret"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import billing, database  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)


# Issue rows / listing status are global: snapshot and restore so
# eligibility tests never leak into the other cases in this file.
@pytest.fixture(autouse=True)
def _restore_issues_and_listing():
    with database.connect() as conn:
        issues = [dict(r) for r in conn.execute("SELECT * FROM issues")]
        roster = [dict(r) for r in conn.execute(
            "SELECT * FROM issue_characters")]
        listing = {r[0]: r[1] for r in conn.execute(
            "SELECT id, listing_status FROM characters")}
    yield
    with database.connect() as conn:
        conn.execute("DELETE FROM issue_characters")
        conn.execute("DELETE FROM issues")
        for row in issues:
            cols = ", ".join(row)
            conn.execute(
                f"INSERT INTO issues ({cols})"
                f" VALUES ({', '.join('?' * len(row))})",
                tuple(row.values()))
        for row in roster:
            cols = ", ".join(row)
            conn.execute(
                f"INSERT INTO issue_characters ({cols})"
                f" VALUES ({', '.join('?' * len(row))})",
                tuple(row.values()))
        for cid, status in listing.items():
            conn.execute(
                "UPDATE characters SET listing_status = ? WHERE id = ?",
                (status, cid))


def _insert_issue(offset, roster):
    now = database.issue_now()
    total = now.year * 12 + (now.month - 1) + offset
    year, month = total // 12, total % 12 + 1
    starts, ends = database._month_window(year, month)
    key = f"{year:04d}-{month:02d}"
    with database.connect() as conn:
        cur = conn.execute(
            "INSERT INTO issues (issue_key, title, status, starts_at,"
            " ends_at, grace_until, is_inaugural, published_at,"
            " created_at, updated_at) VALUES (?, ?, 'published', ?, ?,"
            " ?, 0, ?, ?, ?)",
            (key, f"{key}号", starts.isoformat(), ends.isoformat(),
             (ends + timedelta(days=7)).isoformat(),
             database._now_iso(), database._now_iso(),
             database._now_iso()))
        for i, cid in enumerate(roster):
            conn.execute(
                "INSERT INTO issue_characters"
                " (issue_id, character_id, sort_order, is_new,"
                " is_carryover) VALUES (?, ?, ?, 0, 0)",
                (cur.lastrowid, cid, i))


def _set_issues(*issue_rosters):
    with database.connect() as conn:
        conn.execute("DELETE FROM issue_characters")
        conn.execute("DELETE FROM issues")
    for offset, roster in issue_rosters:
        _insert_issue(offset, roster)


def _subscribe_premium(device_id):
    database.upsert_subscription(
        device_id=device_id, platform="google",
        product_id="penpal_premium_monthly", tier="premium",
        purchase_token_hash=hashlib.sha256(
            f"switch-{device_id}".encode()).hexdigest(),
        original_transaction_id=None, status="active",
        expires_at=(datetime.now(timezone.utc)
                    + timedelta(days=30)).isoformat(),
        auto_renew=True)
    assert billing.current_tier(device_id) == "premium"


def _switch(tok, cid):
    return client.post(f"/api/v1/relationships/{cid}/switch",
                       headers=_auth(tok))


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

    # Legacy switch endpoint activates UK01 WITHOUT pausing US01:
    # active pen pals are unlimited.
    r = client.post("/api/v1/relationships/UK01/switch",
                    headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "active"
    assert r.json()["paused_character_ids"] == []
    assert database.get_relationship(device_id, "US01")["status"] == "active"
    thread = client.get("/api/v1/letters?character_id=US01",
                        headers=_auth(tok))
    assert thread.status_code == 200
    assert len(thread.json()) == 1  # preserved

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

    r = client.post("/api/v1/relationships/US01/switch",
                    headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["paused_character_ids"] == []
    chars = {c["id"]: c for c in
             client.get("/api/v1/characters", headers=_auth(tok)).json()}
    assert chars["US01"]["relationship_status"] == "active"
    assert chars["UK01"]["relationship_status"] == "active"
    assert chars["US01"]["active_character_ids"] == ["UK01", "US01"]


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


# ---------- switch eligibility == send eligibility (review P1) ----------

_CURRENT = ["US01", "UK01", "CA01", "AU01", "SG01",
            "US05", "UK03", "CA03", "AU03", "AI01"]
_PAST = ["US02", "US03", "UK02", "CA02", "AU02",
         "SG02", "TW01", "HK01", "US04", "AI01"]


def test_switch_refused_for_archive_locked_like_send():
    tok, device_id = _registered(
        f"switch-archive-{uuid.uuid4().hex[:8]}@example.com")
    _set_issues((-2, _PAST), (0, _CURRENT))  # US02 archive only
    database.start_relationship(device_id, "US01", 1)
    r_send = _send(tok, "US02")
    assert r_send.status_code == 403, r_send.text
    assert r_send.json()["code"] == "character_not_in_current_issue"
    r = _switch(tok, "US02")
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "character_not_in_current_issue"
    # A refused switch disturbs nobody: US01 stays active, no US02
    # relationship was created or paused into existence.
    assert database.get_relationship(device_id, "US01")["status"] == "active"
    assert database.get_relationship(device_id, "US02") is None


def test_switch_refused_for_unpublished_even_premium():
    tok, device_id = _registered(
        f"switch-unpub-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_premium(device_id)
    _set_issues((0, _CURRENT))  # US02 never published
    r_send = _send(tok, "US02")
    assert r_send.status_code == 403, r_send.text
    r = _switch(tok, "US02")
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "character_not_in_current_issue"
    assert database.get_relationship(device_id, "US02") is None
    # ...but a default-seat pen pal stays switchable unpublished,
    # exactly as sending to them stays allowed.
    _set_issues((0, [c for c in _CURRENT if c != "US01"]))
    r = _switch(tok, "US01")
    assert r.status_code == 200, r.text


def test_switch_refused_for_retired_without_right():
    tok, device_id = _registered(
        f"switch-retired-{uuid.uuid4().hex[:8]}@example.com")
    _set_issues((0, _CURRENT + ["US02"]))
    with database.connect() as conn:
        conn.execute(
            "UPDATE characters SET listing_status = 'retired'"
            " WHERE id = 'US02'")
    database.start_relationship(device_id, "US01", 1)
    r_send = _send(tok, "US02")
    assert r_send.status_code == 403, r_send.text
    r = _switch(tok, "US02")
    assert r.status_code == 403, r.text
    assert r.json()["code"] == r_send.json()["code"]
    assert database.get_relationship(device_id, "US01")["status"] == "active"


def test_switch_allowed_archive_premium_ticket_and_communicated():
    # Premium redeems the archive: switch allowed.
    tok, device_id = _registered(
        f"switch-prem-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_premium(device_id)
    _set_issues((-2, _PAST), (0, _CURRENT))
    r = _switch(tok, "US02")
    assert r.status_code == 200, r.text

    # A stored ticket (points/invite) redeems the archive for free.
    tok2, dev2 = _registered(
        f"switch-ticket-{uuid.uuid4().hex[:8]}@example.com")
    database.grant_unlock(dev2, "US02", "points")
    r = _switch(tok2, "US02")
    assert r.status_code == 200, r.text

    # An established contact never re-locks — even archive + retired
    # + paused, switching back stays allowed like sending.
    tok3, dev3 = _registered(
        f"switch-comm-{uuid.uuid4().hex[:8]}@example.com")
    database.create_user_letter(
        dev3, "US02", "以前写过信。", "2026-12-27T00:00:00+00:00",
        True, status="replied")
    database.start_relationship(dev3, "US01", 1)
    with database.connect() as conn:
        conn.execute(
            "INSERT INTO relationships (device_id, character_id, status,"
            " created_at, updated_at) VALUES (?, 'US02', 'paused', ?, ?)",
            (dev3, database._now_iso(), database._now_iso()))
        conn.execute(
            "UPDATE characters SET listing_status = 'retired'"
            " WHERE id = 'US02'")
    r = _switch(tok3, "US02")
    assert r.status_code == 200, r.text
    assert r.json()["paused_character_ids"] == []
    assert database.get_relationship(dev3, "US01")["status"] == "active"


def test_first_letter_urgent_survives_second_send(monkeypatch):
    """ChatGPT P1: urgent follows the letter (is_account_first),
    not the account's current letter count. Premium sends a second
    letter while the first is still in transit; processing the
    first later is still urgent, the second never is."""
    from app import replies
    tok, device_id = _registered("switch-urgent@example.com")
    _subscribe_premium(device_id)
    r1 = _send(tok, "US01")
    assert r1.status_code == 201, r1.text
    r2 = _send(tok, "UK01")
    assert r2.status_code == 201, r2.text
    first = database.get_letter(device_id, r1.json()["id"])
    second = database.get_letter(device_id, r2.json()["id"])
    assert first["is_account_first"] == 1
    assert second["is_account_first"] == 0
    # In-transit sends advanced nothing.
    assert database.get_persona(
        device_id, "US01")["interaction_count"] == 0
    assert database.get_persona(
        device_id, "UK01")["interaction_count"] == 0

    seen = []

    def fake_generate(char, text, **kwargs):
        seen.append(kwargs.get("urgent"))
        return "收到你的信，很高兴读到。慢慢来，我们一封一封写。"

    monkeypatch.setattr(replies, "generate_reply_text", fake_generate)
    out = replies.process_due_replies(
        device_id, day="2999-01-01T00:00:00+00:00")
    assert out["replied"] == 2, out
    assert seen == [True, False]
    # Completed exchanges advance exactly once each.
    assert database.get_persona(
        device_id, "US01")["interaction_count"] == 1
    assert database.get_persona(
        device_id, "UK01")["interaction_count"] == 1


def test_in_transit_send_does_not_advance_persona_but_snapshots():
    """ChatGPT P2: send only snapshots cadence; count/stage/
    familiarity/last_interaction move after the reply commits."""
    tok, device_id = _registered("switch-noadvance@example.com")
    database.update_persona(device_id, "US01", {
        "interaction_count": 6, "relationship_stage": "熟悉",
        "interaction_familiarity": 0.5,
        "last_interaction_at": "2020-01-01T00:00:00+00:00"})
    before = database.get_persona(device_id, "US01")
    r = _send(tok, "US01")
    assert r.status_code == 201, r.text
    after = database.get_persona(device_id, "US01")
    for key in ("interaction_count", "relationship_stage",
                "interaction_familiarity", "last_interaction_at",
                "cadence_state"):
        assert after[key] == before[key], key
    letter = database.get_letter(device_id, r.json()["id"])
    assert letter["cadence_state_snapshot"] == "dormant"
    assert letter["cadence_gap_days_snapshot"] > 365


def test_grandfather_two_photos_never_share_carrier():
    """Gemini P2: two legacy photos falling back in one migration
    must not both attach to the same carrier letter."""
    _tok, device_id = _registered("switch-grandfather@example.com")
    # 9 ordinary replies: life1 (2), life2 (5), life3 (9) all due.
    for _ in range(9):
        database.create_reply_letter(device_id, "US01", "旧回信。")
    with database.connect() as conn:
        conn.execute(
            "DELETE FROM settings WHERE key = ?",
            (database.LEGACY_PHOTO_GRANDFATHER_MIGRATION,))
        conn.execute(
            "DELETE FROM enclosed_photos WHERE device_id = ?",
            (device_id,))
        conn.execute(
            "UPDATE letters SET enclosed_photo = NULL"
            " WHERE device_id = ?", (device_id,))
    database._migrate_enclosed_photos()
    with database.connect() as conn:
        rows = conn.execute(
            "SELECT photo_id, letter_id FROM enclosed_photos"
            " WHERE device_id = ? ORDER BY photo_id",
            (device_id,)).fetchall()
        carriers = conn.execute(
            "SELECT id FROM letters WHERE device_id = ?"
            " AND enclosed_photo IS NOT NULL", (device_id,)).fetchall()
    assert len(rows) == 3
    assert len({r["letter_id"] for r in rows}) == 3
    assert len(carriers) == 3


def test_interaction_outbox_crash_retry_exactly_once():
    """ChatGPT P1: reply commit + persona advancement are decoupled
    by a transactional outbox. Simulating a crash after the claim
    (no drain): persona untouched, event pending; draining advances
    exactly once, re-draining never double-counts, and a failing
    compute leaves the event pending for retry."""
    from app import evolution
    tok, device_id = _registered("switch-outbox@example.com")
    r = _send(tok, "US01")
    assert r.status_code == 201, r.text
    letter_id = r.json()["id"]
    # Claim + reply commit WITHOUT draining = crash window.
    reply = database.claim_and_create_reply(
        device_id, letter_id, "US01", "收到你的信，很高兴。")
    assert reply is not None
    assert database.get_persona(
        device_id, "US01")["interaction_count"] == 0
    pending = [e for e in database.list_pending_interaction_events()
               if e["letter_id"] == letter_id]
    assert len(pending) == 1
    # Failing compute: rolls back, stays pending, persona untouched.
    def boom(persona, event):
        raise RuntimeError("simulated crash mid-advance")
    with pytest.raises(RuntimeError):
        database.apply_interaction_event(letter_id, boom)
    assert database.get_persona(
        device_id, "US01")["interaction_count"] == 0
    assert [e for e in database.list_pending_interaction_events()
            if e["letter_id"] == letter_id]
    # Drain (restart/scheduler): advances once; second drain no-op.
    out = evolution.process_interaction_events()
    assert out["advanced"] >= 1
    assert database.get_persona(
        device_id, "US01")["interaction_count"] == 1
    evolution.process_interaction_events()
    assert database.get_persona(
        device_id, "US01")["interaction_count"] == 1


def test_interaction_outbox_failure_logged_and_counted(monkeypatch,
                                                         caplog):
    """Review P2: a failing outbox event must not fail silently.
    Each failed drain logs the identifiers (never letter content)
    and bumps attempts on the pending row; the eventual success
    still advances exactly once."""
    import logging

    from app import evolution
    tok, device_id = _registered("switch-outbox-log@example.com")
    r = _send(tok, "US01")
    assert r.status_code == 201, r.text
    letter_id = r.json()["id"]
    reply = database.claim_and_create_reply(
        device_id, letter_id, "US01", "回信正文不应进日志。")
    assert reply is not None

    def boom(letter_id_, compute):
        raise RuntimeError("poison event")

    monkeypatch.setattr(database, "apply_interaction_event", boom)
    with caplog.at_level(logging.ERROR, logger="app.evolution"):
        out = evolution.process_interaction_events()
        evolution.process_interaction_events()
    assert out["failed"] >= 1
    assert f"letter_id={letter_id}" in caplog.text
    assert "poison event" in caplog.text
    assert "回信正文不应进日志" not in caplog.text
    pending = [e for e in database.list_pending_interaction_events()
               if e["letter_id"] == letter_id]
    assert len(pending) == 1
    assert pending[0]["attempts"] == 2
    assert database.get_persona(
        device_id, "US01")["interaction_count"] == 0
    # Recovery: success counts its own attempt and advances once.
    monkeypatch.undo()
    evolution.process_interaction_events()
    assert database.get_persona(
        device_id, "US01")["interaction_count"] == 1
    with database.connect() as conn:
        row = conn.execute(
            "SELECT status, attempts FROM interaction_events"
            " WHERE letter_id = ?", (letter_id,)).fetchone()
    assert row["status"] == "done"
    assert row["attempts"] == 3


def test_grandfather_fallback_never_stacks_on_claimed_carrier():
    """ChatGPT P2: when every reply already carries a photo, the
    grandfather fallback records album visibility with NO carrier
    instead of stacking onto the threshold letter."""
    _tok, device_id = _registered("switch-grandfather-fallback@example.com")
    for _ in range(9):
        database.create_reply_letter(device_id, "US01", "旧回信。")
    with database.connect() as conn:
        conn.execute(
            "DELETE FROM settings WHERE key = ?",
            (database.LEGACY_PHOTO_GRANDFATHER_MIGRATION,))
        conn.execute(
            "DELETE FROM enclosed_photos WHERE device_id = ?",
            (device_id,))
        conn.execute(
            "UPDATE letters SET enclosed_photo = ? WHERE device_id = ?",
            ('{"photo_id": "legacy-other"}', device_id))
    database._migrate_enclosed_photos()
    with database.connect() as conn:
        rows = conn.execute(
            "SELECT photo_id, letter_id FROM enclosed_photos"
            " WHERE device_id = ? AND photo_id != 'legacy-other'",
            (device_id,)).fetchall()
    assert len(rows) == 3
    assert all(r["letter_id"] is None for r in rows)


def test_account_first_backfill_runs_once():
    """Xiaowei P2: backfill is marker-guarded; deleting the flagged
    first letter and restarting never promotes the second."""
    _tok, device_id = _registered("switch-backfill-once@example.com")
    with database.connect() as conn:
        conn.execute(
            "DELETE FROM settings WHERE key = ?",
            (database.ACCOUNT_FIRST_BACKFILL_MIGRATION,))
        ids = []
        for _ in range(2):
            cur = conn.execute(
                "INSERT INTO letters (device_id, character_id, direction,"
                " text, status, created_at) VALUES (?, 'US01', 'user',"
                " 'x', 'replied', datetime('now'))", (device_id,))
            ids.append(cur.lastrowid)
    database._migrate_columns()
    first = database.get_letter(device_id, ids[0])
    assert first["is_account_first"] == 1
    with database.connect() as conn:
        conn.execute("DELETE FROM letters WHERE id = ?", (ids[0],))
    database._migrate_columns()
    second = database.get_letter(device_id, ids[1])
    assert second["is_account_first"] == 0


def test_unlimited_active_and_premium_daily_rules():
    tok, device_id = _registered(
        f"unlimited-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_premium(device_id)
    # Premium: 3/day across recipients, max 1/day to same pen pal.
    # First letter today (not account-first after backdating below
    # is covered separately) — here account first is ~1 minute.
    assert _send(tok, "US01").status_code == 201
    r = _send(tok, "US01")
    assert r.status_code == 429
    assert r.json()["code"] == "character_daily_limit"
    assert _send(tok, "UK01").status_code == 201
    assert _send(tok, "CA01").status_code == 201
    r = _send(tok, "AU01")
    assert r.status_code == 429
    assert r.json()["code"] == "daily_send_limit"
    for cid in ("AU01", "SG01", "AI01", "US02"):
        assert database.start_relationship(
            device_id, cid)["status"] == "active"
    assert database.active_relationship_count(device_id) >= 7
    status = client.get("/api/v1/membership/status",
                        headers=_auth(tok)).json()
    assert status["max_active_characters"] is None
    assert status["daily_send_cap"] == 3
    assert status["expedite_per_month"] == 2


def test_free_daily_letter_while_previous_in_transit_unread():
    tok, device_id = _registered(
        f"intransit-{uuid.uuid4().hex[:8]}@example.com")
    assert _send(tok, "US01", "第一封。").status_code == 201
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET created_at = datetime('now', '-1 day')"
            " WHERE device_id = ?", (device_id,))
    r = _send(tok, "US01", "第二封，第一封还在路上。")
    assert r.status_code == 201, r.text
    assert _due_hours(r.json()) > 48  # free +3 days
    thread = client.get("/api/v1/letters?character_id=US01",
                        headers=_auth(tok)).json()
    assert [x["status"] for x in thread] == ["in_transit", "in_transit"]


def test_points_archive_hint_and_admin_character_queue():
    tok, device_id = _registered(
        f"points-{uuid.uuid4().hex[:8]}@example.com")
    _set_issues((-2, _PAST), (0, _CURRENT))
    body = client.get("/api/v1/characters/US02",
                      headers=_auth(tok)).json()
    assert body["issue_status"] == "archive"
    assert body["open_paths"]["points_threshold"] == 100
    assert body["open_paths"]["archive_redeem"] is True
    # Admin-added pen pals join the points queue after the seed 15.
    database.create_character({
        "id": "ZZ01", "name": "新笔友", "age": 30,
        "gender": "女", "occupation": "教师", "writing_style": "平实", "city": "测试市", "country": "CN",
        "personality": "温和", "life_history": "普通生活。",
        "boundaries": "知己", "motto": "慢慢来",
        "name_en": "New", "occupation_en": "Teacher",
        "city_en": "Test", "personality_en": "Calm",
        "life_history_en": "Ordinary.", "boundaries_en": "Confidant",
        "motto_en": "Slowly"})
    queue = database.points_unlock_queue()
    assert queue[-1] == "ZZ01"
    assert database.points_unlock_threshold(len(queue) - 1) == 1700
    with database.connect() as conn:
        conn.execute("DELETE FROM characters WHERE id = 'ZZ01'")


def test_downgrade_points_permanent_choice_relocks_unwritten():
    tok, device_id = _registered(
        f"downgrade-{uuid.uuid4().hex[:8]}@example.com")
    database.grant_unlock(device_id, "US02", "points_or_referral")
    database.grant_unlock(device_id, "US03", "member_choice")
    database.grant_unlock(device_id, "US04", "member_choice")
    database.create_user_letter(
        device_id, "US04", "写过了。", "2026-12-27T00:00:00+00:00",
        True, status="replied")
    free = database.unlocked_character_ids(device_id, "free")
    assert "US02" in free       # points ticket permanent
    assert "US03" not in free   # choice unwritten re-locks
    assert "US04" in free       # choice written-to permanent


def _subscribe_member(device_id):
    database.upsert_subscription(
        device_id=device_id, platform="google",
        product_id="penpal_member_monthly", tier="member",
        purchase_token_hash=hashlib.sha256(
            f"member-{device_id}".encode()).hexdigest(),
        original_transaction_id=None, status="active",
        expires_at=(datetime.now(timezone.utc)
                    + timedelta(days=30)).isoformat(),
        auto_renew=True)
    assert billing.current_tier(device_id) == "member"


def test_member_two_per_day_and_expedite_once_month():
    tok, device_id = _registered(
        f"member-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    r1 = _send(tok, "US01")
    assert r1.status_code == 201, r1.text
    # Account first already due ~1min: expedite refused, no quota burn.
    r = client.post(f"/api/v1/letters/{r1.json()['id']}/expedite",
                    headers=_auth(tok))
    assert r.status_code == 409
    r2 = _send(tok, "UK01")
    assert r2.status_code == 201, r2.text
    assert 20 < _due_hours(r2.json()) < 28  # member +1 day
    r = _send(tok, "CA01")
    assert r.status_code == 429
    assert r.json()["code"] == "daily_send_limit"
    # Expedite second letter: due now, quota 1/month consumed.
    r = client.post(f"/api/v1/letters/{r2.json()['id']}/expedite",
                    headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["expedite_remaining"] == 0
    assert r.json()["letter"]["expedited_at"]
    r = client.post(f"/api/v1/letters/{r2.json()['id']}/expedite",
                    headers=_auth(tok))
    assert r.status_code == 409  # already expedited/due, no double burn
    status = client.get("/api/v1/membership/status",
                        headers=_auth(tok)).json()
    assert status["daily_send_cap"] == 2
    assert status["archive_tickets"] == 1
    assert status["expedite_remaining"] == 0


def test_premium_first_today_12h_and_expedite_two():
    tok, device_id = _registered(
        f"prem12-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_premium(device_id)
    # Burn account-first yesterday.
    assert _send(tok, "US01").status_code == 201
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET created_at = datetime('now', '-1 day')"
            " WHERE device_id = ?", (device_id,))
    r1 = _send(tok, "UK01")
    assert r1.status_code == 201, r1.text
    assert 11 < _due_hours(r1.json()) < 13  # premium first today 12h
    r2 = _send(tok, "CA01")
    assert 20 < _due_hours(r2.json()) < 28  # later today +1 day
    for letter in (r1.json(), r2.json()):
        r = client.post(f"/api/v1/letters/{letter['id']}/expedite",
                        headers=_auth(tok))
        assert r.status_code == 200, r.text
    r3 = _send(tok, "AU01")
    assert r3.status_code == 201
    r = client.post(f"/api/v1/letters/{r3.json()['id']}/expedite",
                    headers=_auth(tok))
    assert r.status_code == 429
    assert r.json()["code"] == "expedite_quota_exceeded"


def test_archive_ticket_accrual_cap_two():
    tok, device_id = _registered(
        f"ticket-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    state = database.entitlement_state(device_id, "member")
    assert state["archive_tickets"] == 1  # first ticket immediate
    with database.connect() as conn:
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at = ?"
            " WHERE device_id = ?",
            ((datetime.now(timezone.utc)
              - timedelta(days=95)).isoformat(), device_id))
    state = database.entitlement_state(device_id, "member")
    assert state["archive_tickets"] == 2  # cap, no banking beyond


def test_archive_ticket_anchor_freezes_while_nonmember():
    """20 member days + 90 free days must NOT bank a ticket on
    rejoin; the remaining ~10 member days still count (freeze,
    not reset). Premium freezes the same way."""
    tok, device_id = _registered(
        f"freeze-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    now = datetime.now(timezone.utc)
    with database.connect() as conn:
        # Anchor 110d ago, last seen 90d ago: 20d member progress,
        # then 90d away.
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at = ?,"
            " ticket_anchor_last_seen_at = ? WHERE device_id = ?",
            ((now - timedelta(days=110)).isoformat(),
             (now - timedelta(days=90)).isoformat(), device_id))
    # Sighted as free: anchor shifts +90d, progress frozen at 20d.
    assert database.entitlement_state(
        device_id, "free")["archive_tickets"] == 1
    # Rejoining as member gains nothing from the free gap.
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    # 11 more member days complete the 30d period (subscription
    # segment start backdated with the clock, as real passage
    # would leave it 11d in the past).
    with database.connect() as conn:
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at ="
            " datetime(ticket_anchor_at, '-11 days'),"
            " ticket_anchor_last_seen_at ="
            " datetime(ticket_anchor_last_seen_at, '-11 days')"
            " WHERE device_id = ?", (device_id,))
        conn.execute(
            "UPDATE subscriptions SET created_at ="
            " datetime(created_at, '-11 days'), period_started_at ="
            " datetime(period_started_at, '-11 days')"
            " WHERE device_id = ?", (device_id,))
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 2


def test_archive_ticket_resubscribe_after_90d_no_banking():
    """No sighting during the lapse: member, 90d unobserved gap,
    resubscribe (new subscription row). The uncovered gap must not
    bank a ticket; pre-lapse partial progress is preserved."""
    tok, device_id = _registered(
        f"resub-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    now = datetime.now(timezone.utc)
    with database.connect() as conn:
        # Anchor 110d ago, last seen 90d ago (20d member progress),
        # then nobody sighted the account while it lapsed.
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at = ?,"
            " ticket_anchor_last_seen_at = ? WHERE device_id = ?",
            ((now - timedelta(days=110)).isoformat(),
             (now - timedelta(days=90)).isoformat(), device_id))
        # Old subscription covered until 90d ago; resubscribe is a
        # new row starting now.
        conn.execute(
            "UPDATE subscriptions SET created_at = ?,"
            " period_started_at = ?, expires_at = ?,"
            " status = 'expired' WHERE device_id = ?",
            ((now - timedelta(days=120)).isoformat(),
             (now - timedelta(days=120)).isoformat(),
             (now - timedelta(days=90)).isoformat(), device_id))
    database.upsert_subscription(
        device_id=device_id, platform="google",
        product_id="penpal_member_monthly", tier="member",
        purchase_token_hash=hashlib.sha256(
            f"resub-{device_id}".encode()).hexdigest(),
        original_transaction_id=None, status="active",
        expires_at=(now + timedelta(days=30)).isoformat(),
        auto_renew=True)
    # 90d gap banks nothing: still the first ticket only.
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    # The preserved 20d progress completes after ~10 more member days.
    with database.connect() as conn:
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at ="
            " datetime(ticket_anchor_at, '-11 days')"
            " WHERE device_id = ?", (device_id,))
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 2


def test_archive_ticket_continuous_member_90d_earns_cap():
    """Continuous membership with no sighting for 90d still accrues
    to the cap: the subscription row covers the whole span."""
    tok, device_id = _registered(
        f"cont-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    now = datetime.now(timezone.utc)
    with database.connect() as conn:
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at = ?,"
            " ticket_anchor_last_seen_at = ? WHERE device_id = ?",
            ((now - timedelta(days=90)).isoformat(),
             (now - timedelta(days=90)).isoformat(), device_id))
        conn.execute(
            "UPDATE subscriptions SET created_at = ?,"
            " period_started_at = ? WHERE device_id = ?",
            ((now - timedelta(days=90)).isoformat(),
             (now - timedelta(days=90)).isoformat(), device_id))
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 2


def test_archive_ticket_same_token_resubscribe_gap90_no_banking():
    """Same purchase token resubscribing after a 90d unobserved
    lapse updates the SAME row in place: period_started_at resets
    to the resubscribe moment so the coverage chain sees the gap.
    No banking; pre-lapse 20d progress preserved."""
    tok, device_id = _registered(
        f"sametok-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    now = datetime.now(timezone.utc)
    with database.connect() as conn:
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at = ?,"
            " ticket_anchor_last_seen_at = ? WHERE device_id = ?",
            ((now - timedelta(days=110)).isoformat(),
             (now - timedelta(days=90)).isoformat(), device_id))
        conn.execute(
            "UPDATE subscriptions SET created_at = ?,"
            " period_started_at = ?, expires_at = ?,"
            " status = 'expired' WHERE device_id = ?",
            ((now - timedelta(days=120)).isoformat(),
             (now - timedelta(days=120)).isoformat(),
             (now - timedelta(days=90)).isoformat(), device_id))
    # Same token as _subscribe_member: same row resurrected.
    row = database.upsert_subscription(
        device_id=device_id, platform="google",
        product_id="penpal_member_monthly", tier="member",
        purchase_token_hash=hashlib.sha256(
            f"member-{device_id}".encode()).hexdigest(),
        original_transaction_id=None, status="active",
        expires_at=(now + timedelta(days=30)).isoformat(),
        auto_renew=True)
    subs = database.list_subscriptions(device_id)
    assert len(subs) == 1  # in-place resurrection, no new row
    period = datetime.fromisoformat(row["period_started_at"])
    assert period > now - timedelta(days=1)  # segment reset to now
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    # Idempotent: a second sighting must not shift again / bank.
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    # Preserved 20d progress completes after ~10 more member days.
    with database.connect() as conn:
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at ="
            " datetime(ticket_anchor_at, '-11 days')"
            " WHERE device_id = ?", (device_id,))
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 2


def test_archive_ticket_continuous_renewal_keeps_period_start():
    """Continuous renewal of the same token (renewed before expiry)
    keeps period_started_at at the original segment start, so 90d
    of continuous membership still accrues to the cap."""
    tok, device_id = _registered(
        f"renew-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    now = datetime.now(timezone.utc)
    segment_start = now - timedelta(days=90)
    with database.connect() as conn:
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at = ?,"
            " ticket_anchor_last_seen_at = ? WHERE device_id = ?",
            (segment_start.isoformat(), segment_start.isoformat(),
             device_id))
        # Subscribed 90d ago, current period still running.
        conn.execute(
            "UPDATE subscriptions SET created_at = ?,"
            " period_started_at = ?, expires_at = ?"
            " WHERE device_id = ?",
            (segment_start.isoformat(), segment_start.isoformat(),
             (now + timedelta(days=1)).isoformat(), device_id))
    row = database.upsert_subscription(
        device_id=device_id, platform="google",
        product_id="penpal_member_monthly", tier="member",
        purchase_token_hash=hashlib.sha256(
            f"member-{device_id}".encode()).hexdigest(),
        original_transaction_id=None, status="active",
        expires_at=(now + timedelta(days=31)).isoformat(),
        auto_renew=True)
    assert row["period_started_at"] == segment_start.isoformat()
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 2


def test_archive_ticket_notification_resubscribe_resets_period():
    """Apple notification CAS resurrecting the same row after a 90d
    lapse resets period_started_at inside the UPDATE (no
    read-then-write), so tickets do not bank."""
    tok, device_id = _registered(
        f"casresub-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    now = datetime.now(timezone.utc)
    with database.connect() as conn:
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at = ?,"
            " ticket_anchor_last_seen_at = ? WHERE device_id = ?",
            ((now - timedelta(days=110)).isoformat(),
             (now - timedelta(days=90)).isoformat(), device_id))
        conn.execute(
            "UPDATE subscriptions SET created_at = ?,"
            " period_started_at = ?, expires_at = ?,"
            " status = 'expired' WHERE device_id = ?",
            ((now - timedelta(days=120)).isoformat(),
             (now - timedelta(days=120)).isoformat(),
             (now - timedelta(days=90)).isoformat(), device_id))
    sub = database.list_subscriptions(device_id)[0]
    row = database.update_subscription_if_newer_notification(
        sub["id"], 2000, status="active",
        expires_at=(now + timedelta(days=30)).isoformat(),
        auto_renew=True, last_notification_uuid="cas-resub-1",
        last_notification_signed_date=2000)
    assert row is not None
    period = datetime.fromisoformat(row["period_started_at"])
    assert period > now - timedelta(days=1)
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1


def test_expedite_only_earliest_in_transit_same_penpal():
    tok, device_id = _registered(
        f"exp-earliest-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    assert _send(tok, "UK01").status_code == 201  # burn account-first
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET created_at = datetime('now', '-2 days')"
            " WHERE device_id = ?", (device_id,))
    r1 = _send(tok, "US01")
    assert r1.status_code == 201, r1.text
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET created_at = datetime('now', '-1 day')"
            " WHERE id = ?", (r1.json()["id"],))
    r2 = _send(tok, "US01")
    assert r2.status_code == 201, r2.text
    # Later letter cannot leapfrog the unread earlier one; no burn.
    r = client.post(f"/api/v1/letters/{r2.json()['id']}/expedite",
                    headers=_auth(tok))
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "letter_not_earliest_in_transit"
    status = client.get("/api/v1/membership/status",
                        headers=_auth(tok)).json()
    assert status["expedite_remaining"] == 1
    # Earliest expedites fine and consumes the one monthly quota.
    r = client.post(f"/api/v1/letters/{r1.json()['id']}/expedite",
                    headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["expedite_remaining"] == 0


def test_archive_ticket_concurrent_open_same_penpal_spends_once():
    """ChatGPT P1: two concurrent opens of the same archive pen pal
    spend ONE ticket total; the loser sees the winner's unlock row
    inside its transaction and succeeds without spending (even
    when that was the last ticket)."""
    import threading
    _set_issues((-2, _PAST), (0, _CURRENT))
    tok, device_id = _registered(
        f"ticket-race-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    barrier = threading.Barrier(2)
    results, errors = [], []

    def spend():
        try:
            barrier.wait(timeout=10)
            results.append(
                database.spend_archive_ticket(device_id, "US02"))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=spend) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors
    assert sorted(results) == [0, 0]  # both succeed, one spend
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 0
    assert database.unlock_sources(device_id)["US02"] == "member_ticket"
    # Already-open rights never spend: default seat, communicated,
    # points/referral row, current-issue listing.
    with database.connect() as conn:
        conn.execute(
            "UPDATE entitlement_state SET archive_tickets = 2"
            " WHERE device_id = ?", (device_id,))
    assert database.spend_archive_ticket(device_id, "US01") == 2
    assert database.spend_archive_ticket(device_id, "US05") == 2
    database.grant_unlock(device_id, "US03", "points_or_referral")
    assert database.spend_archive_ticket(device_id, "US03") == 2


@pytest.mark.parametrize("old_status", ["expired", "refunded"])
@pytest.mark.parametrize("path", ["upsert", "update", "cas"])
def test_period_reset_expired_refunded_within_48h(old_status, path):
    """ChatGPT P2: expired/refunded rows get no 2-day renewal
    grace — resubscribing 1 day after expiry/refund starts a new
    coverage segment on all three write paths (Python upsert, SQL
    partial update, Apple CAS), so tickets do not bank."""
    tok, device_id = _registered(
        f"period48-{old_status}-{path}-{uuid.uuid4().hex[:6]}@example.com")
    _subscribe_member(device_id)
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1
    now = datetime.now(timezone.utc)
    with database.connect() as conn:
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at = ?,"
            " ticket_anchor_last_seen_at = ? WHERE device_id = ?",
            ((now - timedelta(days=110)).isoformat(),
             (now - timedelta(days=90)).isoformat(), device_id))
        conn.execute(
            "UPDATE subscriptions SET created_at = ?,"
            " period_started_at = ?, expires_at = ?, status = ?"
            " WHERE device_id = ?",
            ((now - timedelta(days=120)).isoformat(),
             (now - timedelta(days=120)).isoformat(),
             (now - timedelta(days=1)).isoformat(), old_status,
             device_id))
    if path == "upsert":
        row = database.upsert_subscription(
            device_id=device_id, platform="google",
            product_id="penpal_member_monthly", tier="member",
            purchase_token_hash=hashlib.sha256(
                f"member-{device_id}".encode()).hexdigest(),
            original_transaction_id=None, status="active",
            expires_at=(now + timedelta(days=30)).isoformat(),
            auto_renew=True)
    elif path == "update":
        sub = database.list_subscriptions(device_id)[0]
        row = database.update_subscription(
            sub["id"], status="active",
            expires_at=(now + timedelta(days=30)).isoformat(),
            auto_renew=True)
    else:
        sub = database.list_subscriptions(device_id)[0]
        row = database.update_subscription_if_newer_notification(
            sub["id"], 4000, status="active",
            expires_at=(now + timedelta(days=30)).isoformat(),
            auto_renew=True, last_notification_uuid="period48-1",
            last_notification_signed_date=4000)
    assert row is not None
    period = datetime.fromisoformat(row["period_started_at"])
    assert period > now - timedelta(days=1), (old_status, path, row)
    assert database.entitlement_state(
        device_id, "member")["archive_tickets"] == 1


def test_expedite_historical_crisis_letter_no_quota_burn():
    """ChatGPT P2: a legacy in-transit crisis letter (no verdict,
    future due) must not burn expedite quota — the entry
    adjudicates fail-closed, pulls it due-now for the template
    path, and refuses. A proven-harmless ambiguous letter (stored
    verdict) expedites normally."""
    tok, device_id = _registered(
        f"exp-crisis-{uuid.uuid4().hex[:8]}@example.com")
    _subscribe_member(device_id)
    future = (datetime.now(timezone.utc)
              + timedelta(days=2)).isoformat()
    crisis_letter = database.create_user_letter(
        device_id, "US01", "我不想活了，真的撑不下去了。",
        future, False, status="in_transit")
    r = client.post(
        f"/api/v1/letters/{crisis_letter['id']}/expedite",
        headers=_auth(tok))
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "crisis_letter_not_expeditable"
    status = client.get("/api/v1/membership/status",
                        headers=_auth(tok)).json()
    assert status["expedite_remaining"] == 1  # no quota burned
    after = database.get_letter(device_id, crisis_letter["id"])
    assert after["expedited_at"] is None
    assert datetime.fromisoformat(
        after["reply_due_at"]) <= datetime.now(timezone.utc)
    # Direct database call is fail-closed too (ambiguous, no verdict).
    amb = database.create_user_letter(
        device_id, "UK01", "新闻里说有人自杀，我很担心他。",
        future, False, status="in_transit")
    with pytest.raises(database.ExpediteRejected) as exc:
        database.expedite_letter(device_id, amb["id"], "member")
    assert exc.value.code == "crisis_letter_not_expeditable"
    # Stored harmless verdict: expedites and consumes the quota.
    with database.connect() as conn:
        conn.execute(
            "INSERT INTO crisis_intent_verdicts (letter_id, verdict,"
            " created_at) VALUES (?, 'harmless', ?)",
            (amb["id"], database._now_iso()))
    out = database.expedite_letter(device_id, amb["id"], "member")
    assert out["expedite_remaining"] == 0


def test_processing_lease_prevents_duplicate_generation(monkeypatch):
    """ChatGPT P2: scheduler + manual process-due racing one due
    letter generate ONCE — the lease loser queues with
    processing_lease_held; after the winner finishes the lease is
    released and an expired lease is reclaimable (crash recovery)."""
    import threading
    from app import replies
    tok, device_id = _registered(
        f"lease-{uuid.uuid4().hex[:8]}@example.com")
    r1 = _send(tok, "US01")
    assert r1.status_code == 201, r1.text
    letter_id = r1.json()["id"]
    started = threading.Event()
    release = threading.Event()
    calls = []

    def blocking_generate(char, text, **kwargs):
        calls.append(1)
        started.set()
        assert release.wait(timeout=30)
        return "收到你的信，很高兴读到。慢慢来，我们一封一封写。"

    monkeypatch.setattr(
        replies, "generate_reply_text", blocking_generate)
    outcome = {}
    winner = threading.Thread(target=lambda: outcome.setdefault(
        "out", replies.process_due_replies(
            device_id, day="2999-01-01T00:00:00+00:00")))
    winner.start()
    assert started.wait(timeout=30)
    loser = replies.process_due_replies(
        device_id, day="2999-01-01T00:00:00+00:00")
    assert loser["replied"] == 0
    assert loser["details"][0]["code"] == "processing_lease_held"
    release.set()
    winner.join(timeout=30)
    assert outcome["out"]["replied"] == 1, outcome
    assert len(calls) == 1  # generated exactly once
    # Lease released / cleared on reply: nothing held afterwards.
    with database.connect() as conn:
        row = conn.execute(
            "SELECT processing_lease_token FROM letters WHERE id = ?",
            (letter_id,)).fetchone()
    assert row["processing_lease_token"] is None
    # Expired lease (crashed holder) is reclaimable.
    r2 = database.create_user_letter(
        device_id, "UK01", "第二封信，慢慢读。",
        "2026-12-27T00:00:00+00:00", False, status="in_transit")
    token = database.claim_letter_processing(device_id, r2["id"])
    assert token
    assert database.claim_letter_processing(device_id, r2["id"]) is None
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET processing_lease_until = ? WHERE id = ?",
            ((datetime.now(timezone.utc)
              - timedelta(minutes=1)).isoformat(), r2["id"]))
    token2 = database.claim_letter_processing(device_id, r2["id"])
    assert token2 and token2 != token
    database.release_letter_processing(r2["id"], token)  # stale: no-op
    assert database.claim_letter_processing(device_id, r2["id"]) is None
    database.release_letter_processing(r2["id"], token2)
