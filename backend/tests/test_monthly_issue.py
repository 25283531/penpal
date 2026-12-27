"""Monthly issue (月度征友启事): inaugural seed, current/grace/archive
write gate (server-enforced), archive cards vs premium full detail,
redeem via the existing unlock paths (points/invite permanent,
member/premium choice re-locks uncommunicated), admin CRUD + publish
validation, admin character entry.

Issue rows are global state, so every test snapshots and restores
them (and any character it created) — other suites must see the
seeded inaugural issue exactly as before.
"""
import hashlib
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-issue-test-")
os.environ["JWT_SECRET"] = "test-secret"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import admin, billing, database  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)

ROSTER_A = ["US02", "US03", "UK02", "CA02", "AU02",
            "SG02", "TW01", "HK01", "US04", "AI01"]
ROSTER_B = ["US01", "UK01", "CA01", "AU01", "SG01",
            "US05", "UK03", "CA03", "AU03", "AI01"]


@pytest.fixture(autouse=True)
def restore_issues():
    with database.connect() as conn:
        issues = [dict(r) for r in conn.execute("SELECT * FROM issues")]
        roster = [dict(r) for r in conn.execute(
            "SELECT * FROM issue_characters")]
        char_ids = {r[0] for r in conn.execute("SELECT id FROM characters")}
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
        for cid in {r[0] for r in conn.execute(
                "SELECT id FROM characters")} - char_ids:
            conn.execute("DELETE FROM unlocks WHERE character_id = ?",
                         (cid,))
            conn.execute("DELETE FROM characters WHERE id = ?", (cid,))


@pytest.fixture()
def admin_client():
    database.set_setting("admin.password_hash",
                         admin.hash_password("issue-test-password"))
    r = client.post("/api/v1/admin/login",
                    json={"password": "issue-test-password"})
    assert r.status_code == 200, r.text
    yield client
    database.set_setting("admin.password_hash", "")
    with database.connect() as conn:
        conn.execute("DELETE FROM admin_sessions")


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _registered():
    from app import email_auth

    token, code, _png = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": f"issue-{uuid.uuid4().hex[:10]}@example.com",
        "password": "password123", "birth_date": "1996-06-15",
        "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    return r.json()["token"], r.json()["device_id"]


def _subscribe(device_id, tier, expired=False):
    database.upsert_subscription(
        device_id=device_id, platform="google",
        product_id=f"penpal_{tier}_monthly", tier=tier,
        purchase_token_hash=hashlib.sha256(
            f"issue-{device_id}-{tier}".encode()).hexdigest(),
        original_transaction_id=None,
        status="expired" if expired else "active",
        expires_at=(datetime.now(timezone.utc)
                    + timedelta(days=-1 if expired else 30)).isoformat(),
        auto_renew=not expired,
    )
    assert billing.current_tier(device_id) == ("free" if expired else tier)


def _month(offset):
    now = database.issue_now()
    total = now.year * 12 + (now.month - 1) + offset
    year, month = total // 12, total % 12 + 1
    starts, ends = database._month_window(year, month)
    return f"{year:04d}-{month:02d}", starts, ends


def _insert_issue(offset, roster, title=None, inaugural=False,
                  starts=None, ends=None, carryover=()):
    key, m_starts, m_ends = _month(offset)
    starts = starts or m_starts
    ends = ends or m_ends
    with database.connect() as conn:
        cur = conn.execute(
            "INSERT INTO issues (issue_key, title, status, starts_at,"
            " ends_at, grace_until, is_inaugural, published_at,"
            " created_at, updated_at) VALUES (?, ?, 'published', ?, ?,"
            " ?, ?, ?, ?, ?)",
            (key, title or f"{key}号", starts.isoformat(),
             ends.isoformat(),
             (ends + timedelta(days=7)).isoformat(),
             1 if inaugural else 0, database._now_iso(),
             database._now_iso(), database._now_iso()))
        for i, cid in enumerate(roster):
            conn.execute(
                "INSERT INTO issue_characters"
                " (issue_id, character_id, sort_order, is_new,"
                " is_carryover) VALUES (?, ?, ?, 0, ?)",
                (cur.lastrowid, cid, i, 1 if cid in carryover else 0))
    return cur.lastrowid


def _clear_issues():
    with database.connect() as conn:
        conn.execute("DELETE FROM issue_characters")
        conn.execute("DELETE FROM issues")


def _archive_setup():
    """US02 only in a past issue; current issue is roster B."""
    _clear_issues()
    _insert_issue(-2, ROSTER_A)
    _insert_issue(0, ROSTER_B)


def _send(token, cid):
    return client.post("/api/v1/letters",
                       json={"character_id": cid,
                             "text": "你好，我想和你通信。"},
                       headers=_auth(token))


def _char(token, cid):
    r = client.get(f"/api/v1/characters/{cid}", headers=_auth(token))
    assert r.status_code == 200, r.text
    return r.json()


# ---------- inaugural seed ----------

def test_inaugural_issue_seeded_current_month_all_21():
    _clear_issues()
    database.init_db()
    database.init_db()  # idempotent
    issues = database.list_issues()
    assert len(issues) == 1
    issue = issues[0]
    key, _s, _e = _month(0)
    assert issue["issue_key"] == key
    assert issue["is_inaugural"] is True
    assert issue["character_count"] == 21
    assert database.issue_phase(issue) == "current"

    tok, _device = _registered()
    r = client.get("/api/v1/issues/current", headers=_auth(tok))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["timezone"] == "Asia/Shanghai"
    assert body["issue"]["issue_key"] == key
    assert len(body["characters"]) == 21
    us02 = [c for c in body["characters"] if c["id"] == "US02"][0]
    # Current listing opens the first letter even though the legacy
    # unlock ticket has not been earned yet.
    assert us02["issue_status"] == "current"
    assert us02["unlocked"] is False
    assert us02["can_write"] is True
    assert _send(tok, "US02").status_code == 201


def test_current_issue_is_unified_for_everyone():
    _archive_setup()
    tok1, _ = _registered()
    tok2, _ = _registered()
    a = client.get("/api/v1/issues/current", headers=_auth(tok1)).json()
    b = client.get("/api/v1/issues/current", headers=_auth(tok2)).json()
    assert a["issue"]["character_ids"] == b["issue"]["character_ids"] \
        == ROSTER_B
    assert [c["id"] for c in a["characters"]] == ROSTER_B


# ---------- archive gate + redeem paths ----------

def test_archive_write_blocked_and_cards_for_free():
    _archive_setup()
    tok, _device = _registered()
    fields = _char(tok, "US02")
    assert fields["issue_status"] == "archive"
    assert fields["can_write"] is False
    assert fields["open_paths"]["archive_redeem"] is True

    r = _send(tok, "US02")
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "character_not_in_current_issue"

    r = client.get("/api/v1/issues/archive", headers=_auth(tok))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["access"] == "cards"
    assert len(body["issues"]) == 1
    card = [c for c in body["issues"][0]["characters"]
            if c["id"] == "US02"][0]
    assert card["detail_locked"] is True
    assert card["name"] and card["city"] and card["occupation"]
    assert card["motto"] and card["photo_url"]
    assert "personality" not in card and "hobbies" not in card
    # The character detail/list must not leak what the archive
    # endpoint withholds.
    assert fields["detail_locked"] is True
    assert fields["personality"] is None
    assert fields["hobbies"] == []
    listed = [c for c in client.get(
        "/api/v1/characters", headers=_auth(tok)).json()
        if c["id"] == "US02"][0]
    assert listed["detail_locked"] is True
    assert listed["personality"] is None


def test_archive_redeem_points_ticket_is_permanent():
    _archive_setup()
    tok, device_id = _registered()
    # Points/invite entitlement materialises as this unlock source.
    database.grant_unlock(device_id, "US02", "points_or_referral")
    fields = _char(tok, "US02")
    assert fields["can_write"] is True
    assert _send(tok, "US02").status_code == 201


def test_archive_redeem_member_choice_relocks_uncommunicated():
    _archive_setup()
    tok, device_id = _registered()
    _subscribe(device_id, "member")
    # Member still sees archive cards, not full detail.
    body = client.get("/api/v1/issues/archive",
                      headers=_auth(tok)).json()
    assert body["access"] == "cards"
    r = client.post("/api/v1/unlocks/US02/open", headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["can_write"] is True
    # Downgrade before writing: the choice re-locks.
    _subscribe(device_id, "member", expired=True)
    assert _char(tok, "US02")["can_write"] is False
    r = _send(tok, "US02")
    assert r.status_code == 403
    assert r.json()["code"] == "character_not_in_current_issue"


def test_unpublished_cannot_be_redeemed_early():
    _clear_issues()
    _insert_issue(0, ROSTER_B)  # US02 never published
    tok, device_id = _registered()
    _subscribe(device_id, "member")
    r = client.post("/api/v1/unlocks/US02/open", headers=_auth(tok))
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "character_not_in_current_issue"
    assert database.member_choice_remaining(device_id) == 3
    # Premium access is archive access, not early access either:
    # /open is 403 (not the premium all-open 200) and the detail
    # stays locked in detail + list (review P1 x2).
    _subscribe(device_id, "premium")
    r = client.post("/api/v1/unlocks/US02/open", headers=_auth(tok))
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "character_not_in_current_issue"
    fields = _char(tok, "US02")
    assert fields["can_write"] is False
    assert fields["detail_locked"] is True
    assert fields["personality"] is None
    assert fields["hobbies"] == []
    listed = [c for c in client.get(
        "/api/v1/characters", headers=_auth(tok)).json()
        if c["id"] == "US02"][0]
    assert listed["detail_locked"] is True
    assert listed["personality"] is None
    assert _send(tok, "US02").status_code == 403


def test_premium_full_archive_and_relock_uncommunicated():
    _archive_setup()
    tok, device_id = _registered()
    _subscribe(device_id, "premium")
    body = client.get("/api/v1/issues/archive",
                      headers=_auth(tok)).json()
    assert body["access"] == "full"
    entry = [c for c in body["issues"][0]["characters"]
             if c["id"] == "US02"][0]
    assert entry["detail_locked"] is False
    assert entry["personality"]
    assert entry["can_write"] is True
    # Premium -> free without writing: archive access is gone.
    _subscribe(device_id, "premium", expired=True)
    assert _char(tok, "US02")["can_write"] is False
    assert _send(tok, "US02").status_code == 403


def test_premium_can_write_archive():
    _archive_setup()
    tok, device_id = _registered()
    _subscribe(device_id, "premium")
    assert _send(tok, "US02").status_code == 201


# ---------- grace + communicated ----------

def test_grace_window_then_archive():
    _clear_issues()
    now = database.issue_now()
    ends = now - timedelta(days=1)
    starts = ends - timedelta(days=30)
    _insert_issue(-1, ROSTER_A, starts=starts, ends=ends)
    tok, _device = _registered()
    fields = _char(tok, "US02")
    assert fields["issue_status"] == "grace"
    assert fields["can_write"] is True
    body = client.get("/api/v1/issues/current", headers=_auth(tok)).json()
    assert body["issue"] is None
    assert body["grace_issue"]["phase"] == "grace"
    assert "US02" in [c["id"] for c in body["grace_characters"]]
    assert _send(tok, "US02").status_code == 201

    # After grace_until the same listing is archive-only.
    tok2, _ = _registered()
    with database.connect() as conn:
        conn.execute(
            "UPDATE issues SET grace_until = ?",
            ((now - timedelta(hours=1)).isoformat(),))
    assert _char(tok2, "US02")["issue_status"] == "archive"
    assert _send(tok2, "US02").status_code == 403


def test_communicated_contact_survives_archive_and_downgrade():
    _clear_issues()
    _insert_issue(0, ROSTER_A)
    tok, device_id = _registered()
    _subscribe(device_id, "member")
    assert _send(tok, "US02").status_code == 201
    # Issue ends, subscription ends: the contact stays.
    _archive_setup()
    _subscribe(device_id, "member", expired=True)
    fields = _char(tok, "US02")
    assert fields["issue_status"] == "archive"
    assert fields["communicated"] is True
    assert fields["can_write"] is True
    # Reply + backdate so turn-taking/daily cap do not mask the gate.
    database.create_reply_letter(device_id, "US02", "回信，慢慢读。")
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET created_at = ?, status = 'replied'"
            " WHERE device_id = ? AND direction = 'user'",
            ((datetime.now(timezone.utc)
              - timedelta(days=2)).isoformat(), device_id))
    assert _send(tok, "US02").status_code == 201


def test_unpublished_character_not_writable():
    _clear_issues()
    _insert_issue(0, ROSTER_B)  # US02 never listed
    tok, _device = _registered()
    fields = _char(tok, "US02")
    assert fields["issue_status"] == "unpublished"
    assert fields["can_write"] is False
    assert _send(tok, "US02").status_code == 403


def test_retired_rights_survive_premium_upgrade():
    """Retired + member-choice / points ticket: upgrading to
    premium must not drop earned rights. The default seat is NOT
    earned — retirement closes it (no auto-gain for new users)."""
    _archive_setup()
    tok, device_id = _registered()
    _subscribe(device_id, "member")
    database.grant_unlock(device_id, "US02", "member_choice")
    database.grant_unlock(device_id, "US03", "points_or_referral")
    retired = ("US01", "US02", "US03")  # default / choice / points
    try:
        with database.connect() as conn:
            conn.execute(
                "UPDATE characters SET listing_status = 'retired'"
                " WHERE id IN (?, ?, ?)", retired)
        member_unlocked = database.unlocked_character_ids(
            device_id, "member")
        assert "US01" not in member_unlocked  # default seat closed
        for cid in ("US02", "US03"):
            assert cid in member_unlocked
        _subscribe(device_id, "premium")
        unlocked = database.unlocked_character_ids(device_id, "premium")
        assert "US01" not in unlocked
        assert _char(tok, "US01")["can_write"] is False
        for cid in ("US02", "US03"):
            assert cid in unlocked
            fields = _char(tok, cid)
            assert fields["unlocked"] is True
            assert fields["can_write"] is True
    finally:
        with database.connect() as conn:
            conn.execute(
                "UPDATE characters SET listing_status = 'ready'"
                " WHERE id IN (?, ?, ?)", retired)


def test_create_issue_concurrent_same_month_one_wins():
    """Concurrent create of one issue_key: exactly one issue with
    its full roster, the losers get IssueValidationError and no
    orphan issue_characters rows (review P2 rowcount)."""
    from concurrent.futures import ThreadPoolExecutor

    _clear_issues()
    key, starts, ends = _month(3)

    def create(_):
        try:
            return ("ok", database.create_issue(
                key, f"{key}号", starts, ends, ROSTER_A))
        except database.IssueValidationError as e:
            return ("err", e.problems)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(create, range(4)))
    assert [r[0] for r in results].count("ok") == 1
    for kind, payload in results:
        if kind == "err":
            assert any("already exists" in p for p in payload)
    issues = [i for i in database.list_issues()
              if i["issue_key"] == key]
    assert len(issues) == 1
    assert issues[0]["character_ids"] == ROSTER_A
    with database.connect() as conn:
        orphans = conn.execute(
            "SELECT COUNT(*) FROM issue_characters"
            " WHERE issue_id NOT IN (SELECT id FROM issues)"
        ).fetchone()[0]
    assert orphans == 0


# ---------- admin CRUD / publish validation ----------

def _issue_payload(offset, roster):
    key, starts, ends = _month(offset)
    return {"issue_key": key, "title": f"{key}号",
            "starts_at": starts.isoformat(),
            "ends_at": ends.isoformat(),
            "character_ids": roster, "new_character_ids": []}


def test_admin_issue_crud_and_publish_validation(admin_client):
    _clear_issues()
    _insert_issue(0, ROSTER_B, inaugural=True)
    # 9 pen pals: draft is fine, publish validation is not.
    r = admin_client.post("/api/v1/admin/issues",
                          json=_issue_payload(1, ROSTER_A[:9]))
    assert r.status_code == 201, r.text
    draft_id = r.json()["id"]
    r = admin_client.post(f"/api/v1/admin/issues/{draft_id}/validate")
    assert r.json()["valid"] is False
    assert any("10-12" in p for p in r.json()["problems"])
    r = admin_client.post(f"/api/v1/admin/issues/{draft_id}/publish")
    assert r.status_code == 400
    assert r.json()["code"] == "issue_invalid"
    # Fix the roster (10 incl. resident Ari) and publish.
    r = admin_client.put(f"/api/v1/admin/issues/{draft_id}",
                         json={"character_ids": ROSTER_A})
    assert r.status_code == 200, r.text
    r = admin_client.post(f"/api/v1/admin/issues/{draft_id}/publish")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "published"
    assert r.json()["phase"] == "future"
    # Published history is immutable / undeletable.
    r = admin_client.put(f"/api/v1/admin/issues/{draft_id}",
                         json={"character_ids": ROSTER_B})
    assert r.status_code == 400
    r = admin_client.delete(f"/api/v1/admin/issues/{draft_id}")
    assert r.status_code == 400
    # Duplicate month and unknown character are refused at create.
    r = admin_client.post("/api/v1/admin/issues",
                          json=_issue_payload(1, ROSTER_B))
    assert r.status_code == 400
    payload = _issue_payload(2, ROSTER_B + ["ZZ99"])
    r = admin_client.post("/api/v1/admin/issues", json=payload)
    assert r.status_code == 400
    assert "ZZ99" in r.text


def test_admin_publish_requires_ari_and_republish_gap(admin_client):
    _clear_issues()
    _insert_issue(0, ROSTER_A)
    # No Ari.
    roster = [c for c in ROSTER_B if c != "AI01"] + ["US02"]
    r = admin_client.post("/api/v1/admin/issues",
                          json=_issue_payload(1, roster))
    draft_id = r.json()["id"]
    problems = admin_client.post(
        f"/api/v1/admin/issues/{draft_id}/validate").json()["problems"]
    assert any("AI01" in p for p in problems)
    admin_client.delete(f"/api/v1/admin/issues/{draft_id}")
    # Same roster next month: republish gap blocks everyone but Ari.
    r = admin_client.post("/api/v1/admin/issues",
                          json=_issue_payload(1, ROSTER_A))
    draft_id = r.json()["id"]
    problems = admin_client.post(
        f"/api/v1/admin/issues/{draft_id}/validate").json()["problems"]
    assert any("gap of at least 2" in p for p in problems)
    assert not any(p.startswith("AI01") for p in problems)


def test_republish_year_cap():
    _clear_issues()
    year = database.issue_now().year
    # Three appearances this year, spaced so only the cap can block.
    for month in (1, 4, 7):
        starts, ends = database._month_window(year, month)
        with database.connect() as conn:
            cur = conn.execute(
                "INSERT INTO issues (issue_key, title, status,"
                " starts_at, ends_at, grace_until, is_inaugural,"
                " published_at, created_at, updated_at) VALUES"
                " (?, ?, 'published', ?, ?, ?, 0, ?, ?, ?)",
                (f"{year}-{month:02d}", "x", starts.isoformat(),
                 ends.isoformat(),
                 (ends + timedelta(days=7)).isoformat(),
                 database._now_iso(), database._now_iso(),
                 database._now_iso()))
            for i, cid in enumerate(ROSTER_A):
                conn.execute(
                    "INSERT INTO issue_characters"
                    " (issue_id, character_id, sort_order, is_new)"
                    " VALUES (?, ?, ?, 0)", (cur.lastrowid, cid, i))
    starts, ends = database._month_window(year, 10)
    draft = database.create_issue(
        f"{year}-10", "十月号", starts.isoformat(), ends.isoformat(),
        ROSTER_A)
    problems, _warnings = database.validate_issue_publish(draft)
    assert any("max 3 per year" in p for p in problems)


def test_admin_character_entry_draft_then_ready(admin_client):
    _clear_issues()
    _insert_issue(0, ROSTER_B, inaugural=True)
    payload = {
        "id": "ZZ01", "name": "测试笔友", "gender": "女",
        "occupation": "园艺师", "city": "测试市", "motto": "慢慢来",
        "personality": "温和", "writing_style": "短句",
        "boundaries": "知己，非恋人", "life_history": "定稿人生经历。",
    }
    r = admin_client.post("/api/v1/admin/characters", json=payload)
    assert r.status_code == 201, r.text
    assert r.json()["listing_status"] == "draft"
    # Draft is invisible to users.
    tok, _device = _registered()
    ids = [c["id"] for c in client.get(
        "/api/v1/characters", headers=_auth(tok)).json()]
    assert "ZZ01" not in ids
    assert client.get("/api/v1/characters/ZZ01",
                      headers=_auth(tok)).status_code == 404
    # Ready + photo ready, but bilingual fields missing: an issue
    # listing ZZ01 cannot publish yet.
    r = admin_client.put("/api/v1/admin/characters/ZZ01", json={
        "listing_status": "ready", "photo_status": "ready"})
    assert r.status_code == 200, r.text
    roster = ["ZZ01"] + ROSTER_B[:8] + ["AI01"]
    r = admin_client.post("/api/v1/admin/issues",
                          json=_issue_payload(1, roster))
    draft_id = r.json()["id"]
    problems = admin_client.post(
        f"/api/v1/admin/issues/{draft_id}/validate").json()["problems"]
    assert any("ZZ01" in p and "_en" in p for p in problems)
    # Complete the bilingual dossier: validation passes.
    r = admin_client.put("/api/v1/admin/characters/ZZ01", json={
        "name_en": "Test Pen Pal", "occupation_en": "Gardener",
        "city_en": "Test City", "motto_en": "Slowly",
        "personality_en": "Gentle", "writing_style_en": "Short lines",
        "boundaries_en": "Confidant, never a lover",
        "life_history_en": "A settled life story."})
    assert r.status_code == 200, r.text
    r = admin_client.post(f"/api/v1/admin/issues/{draft_id}/validate")
    assert r.json()["valid"] is True, r.text
    r = admin_client.post(f"/api/v1/admin/issues/{draft_id}/publish")
    assert r.status_code == 200, r.text


def test_admin_issues_require_login():
    fresh = TestClient(app)
    assert fresh.get("/api/v1/admin/issues").status_code == 401
    assert fresh.post("/api/v1/admin/characters",
                      json={}).status_code in (401, 422)


def test_retired_no_new_choice_ticket():
    """Member/premium without an existing right cannot newly open
    a retired pen pal; no ticket row is written; can_open_now
    agrees. Existing ticket still opens (early return)."""
    _archive_setup()  # US02 archive
    with database.connect() as conn:
        conn.execute(
            "UPDATE characters SET listing_status = 'retired'"
            " WHERE id = 'US02'")
    try:
        for tier in ("member", "premium"):
            tok, device_id = _registered()
            _subscribe(device_id, tier)
            fields = _char(tok, "US02")
            assert fields["can_open_now"] is False
            assert fields["open_paths"]["member_choice"] is False
            r = client.post("/api/v1/unlocks/US02/open",
                            headers=_auth(tok))
            assert r.status_code == 403, r.text
            assert r.json()["code"] == "character_retired"
            assert "US02" not in database.unlock_sources(device_id)
            assert _send(tok, "US02").status_code == 403
        # Existing points ticket survives retirement + /open.
        tok, device_id = _registered()
        _subscribe(device_id, "member")
        database.grant_unlock(device_id, "US02", "points_or_referral")
        r = client.post("/api/v1/unlocks/US02/open", headers=_auth(tok))
        assert r.status_code == 200, r.text
        assert _char(tok, "US02")["can_write"] is True
    finally:
        with database.connect() as conn:
            conn.execute(
                "UPDATE characters SET listing_status = 'ready'"
                " WHERE id = 'US02'")


def test_unpublished_can_open_now_false_and_current_roster_retired():
    _clear_issues()
    _insert_issue(0, ROSTER_B)  # US02 unpublished, US01 current
    tok, device_id = _registered()
    _subscribe(device_id, "member")
    fields = _char(tok, "US02")
    assert fields["issue_status"] == "unpublished"
    assert fields["can_open_now"] is False
    # Retired current-roster pen pal leaves the current roster.
    with database.connect() as conn:
        conn.execute(
            "UPDATE characters SET listing_status = 'retired'"
            " WHERE id = 'US01'")
    try:
        body = client.get("/api/v1/issues/current",
                          headers=_auth(tok)).json()
        assert "US01" not in [c["id"] for c in body["characters"]]
    finally:
        with database.connect() as conn:
            conn.execute(
                "UPDATE characters SET listing_status = 'ready'"
                " WHERE id = 'US01'")


def test_publish_vs_update_race_roster_immutable():
    """Concurrent publish + roster edit: whichever wins, a
    published issue's roster is one consistent version and a
    later edit is refused (TOCTOU)."""
    from concurrent.futures import ThreadPoolExecutor

    _clear_issues()
    _insert_issue(0, ROSTER_B, inaugural=True)
    key, starts, ends = _month(1)
    draft = database.create_issue(
        key, f"{key}号", starts.isoformat(), ends.isoformat(),
        ROSTER_A)

    def publish():
        try:
            return ("pub", database.publish_issue(draft["id"])["status"])
        except database.IssueValidationError as e:
            return ("pub-err", e.problems)

    def edit():
        try:
            database.update_issue(draft["id"], character_ids=ROSTER_B)
            return ("edit", "ok")
        except database.IssueValidationError as e:
            return ("edit-err", e.problems)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda f: f(), [publish, edit]))
    final = database.get_issue(draft["id"])
    if final["status"] == "published":
        # Roster is exactly the version that was validated.
        assert final["character_ids"] in (ROSTER_A, ROSTER_B)
        try:
            database.update_issue(draft["id"], character_ids=ROSTER_A)
            raise AssertionError("published roster edit must fail")
        except database.IssueValidationError:
            pass
    assert results  # both completed without deadlock


def test_current_grace_no_choice_ticket_or_quota():
    """Current/grace listing already grants writing: can_open_now
    false and /open writes no member/premium choice ticket and
    consumes no quota. Archive still redeems via member choice."""
    # current: US02 in current roster A
    _clear_issues()
    _insert_issue(0, ROSTER_A)
    for tier in ("member", "premium"):
        tok, device_id = _registered()
        _subscribe(device_id, tier)
        fields = _char(tok, "US02")
        assert fields["issue_status"] == "current"
        assert fields["can_write"] is True
        assert fields["can_open_now"] is False
        assert fields["open_paths"]["member_choice"] is False
        before = database.member_choice_remaining(device_id)
        r = client.post("/api/v1/unlocks/US02/open", headers=_auth(tok))
        assert r.status_code == 200, r.text
        assert "US02" not in database.unlock_sources(device_id)
        assert database.member_choice_remaining(device_id) == before
    # grace: US02 in grace window
    _clear_issues()
    now = database.issue_now()
    ends = now - timedelta(days=1)
    _insert_issue(-1, ROSTER_A, starts=ends - timedelta(days=30),
                  ends=ends)
    for tier in ("member", "premium"):
        tok, device_id = _registered()
        _subscribe(device_id, tier)
        fields = _char(tok, "US02")
        assert fields["issue_status"] == "grace"
        assert fields["can_write"] is True
        assert fields["can_open_now"] is False
        before = database.member_choice_remaining(device_id)
        r = client.post("/api/v1/unlocks/US02/open", headers=_auth(tok))
        assert r.status_code == 200, r.text
        assert "US02" not in database.unlock_sources(device_id)
        assert database.member_choice_remaining(device_id) == before
    # archive: member choice still works and consumes quota
    _archive_setup()
    tok, device_id = _registered()
    _subscribe(device_id, "member")
    fields = _char(tok, "US02")
    assert fields["issue_status"] == "archive"
    assert fields["can_open_now"] is True
    before = database.member_choice_remaining(device_id)
    r = client.post("/api/v1/unlocks/US02/open", headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert database.unlock_sources(device_id)["US02"] == "member_choice"
    assert database.member_choice_remaining(device_id) == before - 1


def _zip_bytes(files):
    import io
    import json as _json
    import zipfile as _zf
    buf = io.BytesIO()
    with _zf.ZipFile(buf, "w") as z:
        for name, blob in files.items():
            z.writestr(name, _json.dumps(blob) if isinstance(blob, dict)
                       else blob)
    return buf.getvalue()


_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
_PROFILE = {
    "id": "US07", "name": "测试", "name_en": "Test", "age": 35,
    "gender": "女", "occupation": "教师", "occupation_en": "Teacher",
    "city": "丹佛", "city_en": "Denver", "motto": "慢慢来",
    "motto_en": "Slowly", "personality": "温和",
    "personality_en": "Gentle", "writing_style": "长信",
    "writing_style_en": "Long", "boundaries": "知己",
    "boundaries_en": "Confidant", "life_history": "经历",
    "life_history_en": "Story", "hobbies": ["园艺"], "topics": ["日常"],
}


def test_character_zip_import(admin_client):
    # Avatar padded past the 64KB global body cap: the import-zip
    # route is exempt (own 20MB streaming cap), so this must pass.
    data = _zip_bytes({"US07/profile.json": _PROFILE,
                       "US07/avatar.jpg": _JPEG + b"\x00" * 100_000,
                       "US07/life1.jpg": _JPEG,
                       "US07/life2.jpg": _JPEG, "US07/work.jpg": _JPEG})
    r = admin_client.post("/api/v1/admin/characters/import-zip",
                          content=data,
                          headers={"Content-Type": "application/zip"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["character"]["id"] == "US07"
    assert body["character"]["listing_status"] == "draft"
    assert body["character"]["photo_status"] == "ready"
    assert body["photos"] == ["avatar.jpg", "life1.jpg", "life2.jpg",
                              "life3.jpg"]
    assert body["warnings"] == []
    # Draft pen pals are invisible: avatar 404 until set ready,
    # then served from the data volume. Format spec available.
    assert client.get("/static/photos/US07/avatar.jpg").status_code == 404
    with database.connect() as conn:
        conn.execute("UPDATE characters SET listing_status = 'ready'"
                     " WHERE id = 'US07'")
    assert client.get("/static/photos/US07/avatar.jpg").status_code == 200
    # Malformed character ids never reach the filesystem.
    assert client.get(
        "/static/photos/us07/avatar.jpg").status_code == 404
    assert client.get(
        "/static/photos/US7/avatar.jpg").status_code == 404
    spec = admin_client.get("/api/v1/admin/characters/import-format")
    assert spec.status_code == 200
    assert spec.json()["format"] == "slowfriend-character-zip-v1"
    # Duplicate import refused, no overwrite.
    r = admin_client.post("/api/v1/admin/characters/import-zip",
                          content=data,
                          headers={"Content-Type": "application/zip"})
    assert r.status_code == 400
    # Cleanup so other suites see the seed cast only.
    import shutil
    from app.config import settings
    shutil.rmtree(settings.DATA_DIR / "photos" / "US07",
                  ignore_errors=True)
    with database.connect() as conn:
        conn.execute("DELETE FROM characters WHERE id = 'US07'")


def test_character_zip_import_validation(admin_client):
    bad = _zip_bytes({"profile.json": {"id": "US08"},
                      "avatar.jpg": b"not-jpeg",
                      "../evil.jpg": _JPEG})
    r = admin_client.post("/api/v1/admin/characters/import-zip",
                          content=bad,
                          headers={"Content-Type": "application/zip"})
    assert r.status_code == 400
    msg = r.json().get("detail") or r.json().get("message") or ""
    assert "not a JPEG" in msg and "unsafe" in msg
    assert "profile.name is required" in msg
    r = admin_client.post("/api/v1/admin/characters/import-zip",
                          content=b"nope",
                          headers={"Content-Type": "application/zip"})
    assert r.status_code == 400
    # Wrong field types are a 400 listing, never a 500.
    bad_types = _zip_bytes({
        "profile.json": {**_PROFILE, "id": "US09", "name": ["x"],
                         "age": "35", "hobbies": "园艺",
                         "personality": 42},
        "avatar.jpg": _JPEG})
    r = admin_client.post("/api/v1/admin/characters/import-zip",
                          content=bad_types,
                          headers={"Content-Type": "application/zip"})
    assert r.status_code == 400, r.text
    msg = r.json().get("detail") or ""
    assert "profile.name must be a string" in msg
    assert "profile.age must be 18-120" in msg
    assert "profile.hobbies must be a string list" in msg
    # Malformed id rejected before any photos dir is created.
    bad_id = _zip_bytes({
        "profile.json": {**_PROFILE, "id": "../US"},
        "avatar.jpg": _JPEG})
    r = admin_client.post("/api/v1/admin/characters/import-zip",
                          content=bad_id,
                          headers={"Content-Type": "application/zip"})
    assert r.status_code == 400, r.text
    from app.config import settings as _settings
    assert not (_settings.DATA_DIR / "photos" / ".." / "US").exists()
    # Missing life photos: imports as pending with warnings.
    data = _zip_bytes({"profile.json": {**_PROFILE, "id": "US08"},
                       "avatar.jpg": _JPEG})
    r = admin_client.post("/api/v1/admin/characters/import-zip",
                          content=data,
                          headers={"Content-Type": "application/zip"})
    assert r.status_code == 201, r.text
    assert r.json()["character"]["photo_status"] == "pending"
    assert len(r.json()["warnings"]) == 3
    import shutil
    from app.config import settings
    shutil.rmtree(settings.DATA_DIR / "photos" / "US08",
                  ignore_errors=True)
    with database.connect() as conn:
        conn.execute("DELETE FROM characters WHERE id = 'US08'")


def test_character_zip_corrupt_entries_are_400(admin_client):
    # CRC mismatch: stored (uncompressed) avatar with one payload
    # byte flipped after zipping -> BadZipFile on read, must be a
    # 400 problem list, not a 500, and nothing imported.
    import io
    import zipfile as _zf
    marker = b"\xff\xd8\xff\xe0" + b"SlowfriendCRC!" * 8
    buf = io.BytesIO()
    with _zf.ZipFile(buf, "w", compression=_zf.ZIP_STORED) as z:
        z.writestr("profile.json",
                   __import__("json").dumps({**_PROFILE, "id": "US10"}))
        z.writestr("avatar.jpg", marker)
    data = bytearray(buf.getvalue())
    pos = data.index(b"SlowfriendCRC!")
    data[pos] ^= 0xFF
    r = admin_client.post("/api/v1/admin/characters/import-zip",
                          content=bytes(data),
                          headers={"Content-Type": "application/zip"})
    assert r.status_code == 400, r.text
    assert "avatar.jpg unreadable in zip" in (r.json().get("detail") or "")
    with database.connect() as conn:
        assert conn.execute("SELECT 1 FROM characters WHERE id='US10'"
                            ).fetchone() is None
    from app.config import settings
    assert not (settings.DATA_DIR / "photos" / "US10").exists()

    # Unsupported compression method on avatar.jpg (local + central
    # headers patched to method 99) -> NotImplementedError on read,
    # same 400 contract.
    data = bytearray(_zip_bytes(
        {"profile.json": {**_PROFILE, "id": "US10"},
         "avatar.jpg": _JPEG}))
    # Local file headers: PK\x03\x04, method at +8, name len +26,
    # extra len +28, compressed size +18.
    import struct
    off = 0
    while data[off:off + 4] == b"PK\x03\x04":
        method, = struct.unpack_from("<H", data, off + 8)
        csize, = struct.unpack_from("<I", data, off + 18)
        nlen, elen = struct.unpack_from("<HH", data, off + 26)
        name = bytes(data[off + 30:off + 30 + nlen]).decode()
        if name == "avatar.jpg":
            struct.pack_into("<H", data, off + 8, 99)
        off += 30 + nlen + elen + csize
    # Central directory: PK\x01\x02, method at +10, name len +28,
    # extra +30, comment +32.
    while data[off:off + 4] == b"PK\x01\x02":
        nlen, elen, clen = struct.unpack_from("<HHH", data, off + 28)
        name = bytes(data[off + 46:off + 46 + nlen]).decode()
        if name == "avatar.jpg":
            struct.pack_into("<H", data, off + 10, 99)
        off += 46 + nlen + elen + clen
    r = admin_client.post("/api/v1/admin/characters/import-zip",
                          content=bytes(data),
                          headers={"Content-Type": "application/zip"})
    assert r.status_code == 400, r.text
    assert "avatar.jpg unreadable in zip" in (r.json().get("detail") or "")
    with database.connect() as conn:
        assert conn.execute("SELECT 1 FROM characters WHERE id='US10'"
                            ).fetchone() is None
    assert not (settings.DATA_DIR / "photos" / "US10").exists()


def test_carryover_and_refeature_eligibility(admin_client):
    _clear_issues()
    _insert_issue(-4, ROSTER_A)   # US02 long ago
    _insert_issue(-3, ["AI01"])
    _insert_issue(-2, ["AI01"])
    _insert_issue(-1, ROSTER_B)   # previous issue
    key, starts, ends = _month(0)
    elig = database.issue_eligibility(key)
    by_id = {c["id"]: c for c in elig["characters"]}
    assert elig["previous_issue_key"] == _month(-1)[0]
    assert by_id["US01"]["category"] == "carryover"
    assert by_id["US01"]["carryover_eligible"] is True
    assert by_id["US02"]["category"] == "refeature"
    assert by_id["US02"]["eligible"] is True
    assert by_id["AI01"]["category"] == "resident"
    # Draft carrying US01 over + re-featuring US02 validates clean
    # of republish problems (other roster members rotate in).
    roster = ["US01", "US02", "UK02", "CA02", "AU02", "SG02",
              "TW01", "HK01", "US04", "AI01"]
    draft = database.create_issue(
        key, f"{key}号", starts.isoformat(), ends.isoformat(), roster,
        carryover_character_ids=["US01"])
    problems, _w = database.validate_issue_publish(draft)
    assert not [p for p in problems if "republish" in p
                or "carry-over" in p], problems
    # Without the carry-over mark the same roster breaks the gap.
    draft2 = database.update_issue(draft["id"], character_ids=roster,
                                   carryover_character_ids=[])
    problems, _w = database.validate_issue_publish(draft2)
    assert any("US01" in p and "gap" in p for p in problems), problems
    # Carry-over mark for someone not in previous issue is invalid.
    draft3 = database.update_issue(
        draft["id"], character_ids=roster,
        carryover_character_ids=["US02"])
    problems, _w = database.validate_issue_publish(draft3)
    assert any("US02" in p and "carry-over" in p for p in problems)


def test_character_zip_streaming_cap(admin_client, monkeypatch):
    from app import character_import
    assert character_import.MAX_ZIP_BYTES == 20 * 1024 * 1024
    monkeypatch.setattr(character_import, "MAX_ZIP_BYTES", 1024)
    data = _zip_bytes({"profile.json": {**_PROFILE, "id": "US09"},
                       "avatar.jpg": _JPEG + b"\x00" * 4096})
    r = admin_client.post("/api/v1/admin/characters/import-zip",
                          content=data,
                          headers={"Content-Type": "application/zip"})
    assert r.status_code == 413, r.text
    assert r.json()["code"] == "request_too_large"
    # Other routes keep the 64KB cap.
    r = client.post("/api/v1/auth/register",
                    content=b"x" * 70_000,
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_carryover_chain_third_month_ok_fourth_year_capped():
    _clear_issues()
    # Explicit 2027 months: same calendar year regardless of run date.
    def ins(month, roster, carryover=()):
        starts, ends = database._month_window(2027, month)
        offset = (2027 * 12 + month - 1) - (
            database.issue_now().year * 12
            + database.issue_now().month - 1)
        return _insert_issue(offset, roster, starts=starts, ends=ends,
                             carryover=carryover)
    ins(1, ROSTER_A)                                # US02 origin
    ins(2, ROSTER_A, carryover=["US02"])            # carried once
    # 3rd consecutive month: eligibility + validation must pass
    # (origin issue is part of the chain, not a gap clash).
    elig = database.issue_eligibility("2027-03")
    by_id = {c["id"]: c for c in elig["characters"]}
    assert by_id["US02"]["category"] == "carryover"
    assert by_id["US02"]["carryover_eligible"] is True, by_id["US02"]
    starts, ends = database._month_window(2027, 3)
    draft = database.create_issue(
        "2027-03", "2027-03号", starts.isoformat(), ends.isoformat(),
        ROSTER_A, carryover_character_ids=["US02"])
    problems, _w = database.validate_issue_publish(draft)
    assert not [p for p in problems if p.startswith("US02:")], problems
    # 4th consecutive month in the same year hits the year cap.
    database.delete_issue(draft["id"])
    ins(3, ROSTER_A, carryover=["US02"])
    starts, ends = database._month_window(2027, 4)
    draft = database.create_issue(
        "2027-04", "2027-04号", starts.isoformat(), ends.isoformat(),
        ROSTER_A, carryover_character_ids=["US02"])
    problems, _w = database.validate_issue_publish(draft)
    assert any(p.startswith("US02:") and "max 3" in p
               for p in problems), problems
    assert not any(p.startswith("US02:") and "gap" in p
                   for p in problems), problems
