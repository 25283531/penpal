"""Slowfriend UI P2 backend: enclosed photos, layered visibility,
unlock paths (points cover all 15 / member choice / premium all /
never re-lock), postmark region, signed photo URLs.

Reply generation is driven through database.create_reply_letter /
claim_and_create_reply directly (the same insert path the scheduler
uses), so no LLM is needed.
"""
import hashlib
import os
import tempfile
from datetime import datetime, timedelta, timezone

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-p2-test-")
os.environ["JWT_SECRET"] = "test-secret"

from fastapi.testclient import TestClient  # noqa: E402

from app import billing, database  # noqa: E402
from app.characters import UNLOCK_ORDER  # noqa: E402
from app.main import _character_unlock_fields, app  # noqa: E402
from app.membership import tier_for  # noqa: E402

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


def _subscribe(device_id, tier):
    database.upsert_subscription(
        device_id=device_id, platform="google",
        product_id=f"penpal_{tier}_monthly", tier=tier,
        purchase_token_hash=hashlib.sha256(
            f"p2-{device_id}-{tier}".encode()).hexdigest(),
        original_transaction_id=None, status="active",
        expires_at=(datetime.now(timezone.utc)
                    + timedelta(days=30)).isoformat(),
        auto_renew=True,
    )
    assert billing.current_tier(device_id) == tier


def _expire(device_id, tier):
    database.upsert_subscription(
        device_id=device_id, platform="google",
        product_id=f"penpal_{tier}_monthly", tier=tier,
        purchase_token_hash=hashlib.sha256(
            f"p2-{device_id}-{tier}".encode()).hexdigest(),
        original_transaction_id=None, status="expired",
        expires_at=(datetime.now(timezone.utc)
                    - timedelta(days=1)).isoformat(),
        auto_renew=False,
    )
    assert billing.current_tier(device_id) == "free"


# ---------- enclosed photos: judged timing, no fixed count ----------

def test_enclosed_photo_layers_and_no_repeat():
    _tok, device_id = _registered("p2-photo@example.com")
    enclosed_at = {}
    for n in range(1, 20):
        reply = database.create_reply_letter(
            device_id, "US01", f"第{n}封回信，慢慢读。")
        if reply["enclosed_photo"]:
            enclosed_at[n] = reply["enclosed_photo"]["photo_id"]
    # Plain letters, no intimacy signals: photos wait for the
    # generous backstop — NOT the old fixed 2nd/5th/9th reply.
    assert enclosed_at == {6: "US01:life1", 12: "US01:life2",
                           18: "US01:life3"}
    assert database.sent_photo_ids(device_id, "US01") == [
        "US01:life1", "US01:life2", "US01:life3"]
    # Caption / scene / label travel with the photo.
    reply2 = [l for l in database.list_thread(device_id, "US01")
              if l["enclosed_photo"]][0]
    ep = reply2["enclosed_photo"]
    assert ep["scene"] == "主生活照"
    assert ep["caption"] and ep["caption_en"]
    assert ep["label"] == "AI 生成 · 虚拟人物"
    assert ep["reply_number"] == 6


def test_ari_abstract_layers_only_two():
    _tok, device_id = _registered("p2-ari@example.com")
    got = []
    for _ in range(13):
        reply = database.create_reply_letter(device_id, "AI01", "一封信。")
        if reply["enclosed_photo"]:
            got.append(reply["enclosed_photo"]["photo_id"])
    assert got == ["AI01:life1", "AI01:life2"]


def test_crisis_reply_carries_no_photo_then_catches_up():
    _tok, device_id = _registered("p2-crisis@example.com")
    # First ordinary reply, then a crisis template as reply #2: the
    # life1 layer must NOT ride the crisis letter.
    database.create_reply_letter(device_id, "UK01", "第一封。")
    user = database.create_user_letter(
        device_id, "UK01", "我很难受。", "2026-12-21T00:00:00+00:00", False,
        status="in_transit")
    crisis = database.claim_and_create_reply(
        device_id, user["id"], "UK01",
        "我是 AI 生成的虚拟人物，不是心理咨询师。热线 12356。",
        violation_type="危机转介")
    assert crisis["enclosed_photo"] is None
    # Next ordinary reply catches the layer up, exactly once, when
    # intimacy makes the moment right.
    database.update_persona(device_id, "UK01", {
        "relationship_stage": "熟悉", "relationship_depth": 2})
    nxt = database.create_reply_letter(device_id, "UK01", "慢慢来。")
    assert nxt["enclosed_photo"]["photo_id"] == "UK01:life1"
    again = database.create_reply_letter(device_id, "UK01", "再一封。")
    assert again["enclosed_photo"] is None


def test_letter_api_enclosed_signed_url_and_places():
    tok, device_id = _registered("p2-letter@example.com")
    # Region first so the postmark snapshot carries it.
    r = client.patch("/api/v1/auth/region", headers=_auth(tok), json={
        "region_country": "CN", "region_state": "河南"})
    assert r.status_code == 200, r.text
    r = client.post("/api/v1/letters", headers=_auth(tok), json={
        "character_id": "US01", "text": "你好，这是我的第一封信。"})
    assert r.status_code == 201, r.text
    sent = r.json()
    assert sent["sender_place"] == "河南"
    assert sent["sender_country"] == "CN"
    assert sent["recipient_country"] == "US"
    assert "哥伦布" in sent["recipient_place"]
    assert sent["enclosed_photo"] is None
    # Two replies; with intimacy established the second encloses
    # life1 with a signed URL.
    database.update_persona(device_id, "US01", {
        "relationship_stage": "熟悉", "relationship_depth": 2})
    database.create_reply_letter(device_id, "US01", "回信一。")
    database.create_reply_letter(device_id, "US01", "回信二，夹了相片。")
    r = client.get("/api/v1/letters?character_id=US01", headers=_auth(tok))
    replies = [l for l in r.json() if l["direction"] == "ai"]
    ep = replies[-1]["enclosed_photo"]
    assert ep["photo_id"] == "US01:life1"
    assert ep["photo_url"].startswith("/static/photos/US01/life1.jpg?exp=")
    assert "&sig=" in ep["photo_url"]
    # The signed URL serves; the unsigned guess does not.
    assert client.get(ep["photo_url"], headers=_auth(tok)).status_code == 200
    # Forwarded signed URL without the entitled token: 401.
    assert client.get(ep["photo_url"]).status_code == 401
    assert client.get("/static/photos/US01/life1.jpg").status_code == 403
    assert replies[-1]["sender_country"] == "US"
    assert replies[-1]["recipient_place"] == "河南"


def test_character_photo_layers_per_user():
    tok, device_id = _registered("p2-layers@example.com")
    r = client.get("/api/v1/characters/US01", headers=_auth(tok))
    layers = r.json()["photo_layers"]
    assert [l["opened"] for l in layers] == [False, False, False]
    assert all(l["photo_url"] is None for l in layers)
    assert r.json()["reply_count"] == 0
    for _ in range(5):
        database.create_reply_letter(device_id, "US01", "回信。")
    # Reply count alone opens nothing: no photo was enclosed yet.
    r = client.get("/api/v1/characters/US01", headers=_auth(tok))
    layers = r.json()["photo_layers"]
    assert [l["opened"] for l in layers] == [False, False, False]
    assert r.json()["reply_count"] == 5
    # The backstop reply actually encloses life1; only then it opens.
    database.create_reply_letter(device_id, "US01", "回信。")
    r = client.get("/api/v1/characters/US01", headers=_auth(tok))
    layers = r.json()["photo_layers"]
    assert [l["opened"] for l in layers] == [True, False, False]
    assert layers[0]["photo_url"].startswith("/static/photos/US01/life1.jpg?")
    assert layers[0]["scene"] == "主生活照"
    assert layers[2]["photo_url"] is None and layers[2]["scene"] is None
    # Another user still sees nothing open.
    tok2, _ = _registered("p2-layers2@example.com")
    r = client.get("/api/v1/characters/US01", headers=_auth(tok2))
    assert [l["opened"] for l in r.json()["photo_layers"]] == [False] * 3


def test_backfill_historical_replies_idempotent():
    _tok, device_id = _registered("p2-backfill@example.com")
    # Simulate pre-P2 correspondence: strip enclosed data after
    # creating 9 replies the P2 way, then backfill.
    for _ in range(9):
        database.create_reply_letter(device_id, "CA01", "旧回信。")
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET enclosed_photo = NULL WHERE device_id = ?",
            (device_id,))
        conn.execute(
            "DELETE FROM enclosed_photos WHERE device_id = ?", (device_id,))
        # Simulate a pre-upgrade DB: the one-time grandfather
        # marker does not exist yet.
        conn.execute(
            "DELETE FROM settings WHERE key = ?",
            (database.LEGACY_PHOTO_GRANDFATHER_MIGRATION,))
    database._migrate_enclosed_photos()
    thread = database.list_thread(device_id, "CA01")
    got = {i + 1: l["enclosed_photo"]["photo_id"]
           for i, l in enumerate(thread) if l["enclosed_photo"]}
    assert got == {2: "CA01:life1", 5: "CA01:life2", 9: "CA01:life3"}
    # One-time only: a second run changes nothing, and NEW plain
    # correspondence reaching the old count is NOT backfilled —
    # judged timing governs from here on.
    database._migrate_enclosed_photos()
    assert database.sent_photo_ids(device_id, "CA01") == [
        "CA01:life1", "CA01:life2", "CA01:life3"]
    _tok2, dev2 = _registered("p2-grandfather-new@example.com")
    for _ in range(2):
        database.create_reply_letter(dev2, "UK01", "回信。")
    database._migrate_enclosed_photos()
    database.init_db()  # startup path is likewise a no-op now
    assert database.sent_photo_ids(dev2, "UK01") == []


def test_grandfather_crisis_on_threshold_keeps_photo():
    # Legacy correspondence: ordinary reply, crisis template sitting
    # on the old 2nd-reply threshold, then another ordinary reply.
    # The old visibility arm counted ordinary replies (2), so life1
    # was already open; grandfathering must not lose it to the
    # crisis carrier, and must not put it on the crisis letter.
    tok, device_id = _registered("p2-grandfather-crisis@example.com")
    database.create_reply_letter(device_id, "US01", "第一封回信。")
    user = database.create_user_letter(
        device_id, "US01", "我很难受。", "2026-12-21T00:00:00+00:00",
        False, status="in_transit")
    crisis = database.claim_and_create_reply(
        device_id, user["id"], "US01",
        "我是 AI 生成的虚拟人物，不是心理咨询师。全国统一心理援助热线 12356。",
        violation_type="危机转介")
    database.create_reply_letter(device_id, "US01", "慢慢来。")
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET enclosed_photo = NULL WHERE device_id = ?",
            (device_id,))
        conn.execute(
            "DELETE FROM enclosed_photos WHERE device_id = ?", (device_id,))
        conn.execute(
            "DELETE FROM settings WHERE key = ?",
            (database.LEGACY_PHOTO_GRANDFATHER_MIGRATION,))
    database._migrate_enclosed_photos()
    assert database.sent_photo_ids(device_id, "US01") == ["US01:life1"]
    thread = database.list_thread(device_id, "US01")
    carriers = [l for l in thread if l["enclosed_photo"]]
    assert len(carriers) == 1
    assert carriers[0]["id"] != crisis["id"]
    assert carriers[0]["enclosed_photo"]["photo_id"] == "US01:life1"
    # Album + direct link agree the photo is received.
    r = client.get("/api/v1/characters/US01", headers=_auth(tok))
    layers = r.json()["photo_layers"]
    assert layers[0]["opened"] is True and layers[0]["photo_url"]
    assert client.get(
        layers[0]["photo_url"], headers=_auth(tok)).status_code == 200


# ---------- unlock paths ----------

def test_points_tiers_cover_all_15():
    assert len(database.POINTS_UNLOCK_THRESHOLDS) == 15
    assert database.POINTS_UNLOCK_THRESHOLDS[:2] == (100, 300)
    assert database.points_unlocks(1600) == 15
    _tok, device_id = _registered("p2-points@example.com")
    for i in range(1600):
        database.award_point(device_id, "write", ref_id=f"p2w{i}")
    entitled = database.evaluate_unlocks(device_id)
    assert entitled == UNLOCK_ORDER
    unlocked = set(database.unlocked_character_ids(device_id))
    assert set(UNLOCK_ORDER) <= unlocked  # incl. the old "coming soon" 8


def test_locked_character_open_paths_explicit():
    # Restore a current issue (other tests archive it): HK01 listed
    # current, so no archive points hint.
    with database.connect() as conn:
        conn.execute(
            "UPDATE issues SET starts_at = datetime('now', '-1 day'),"
            " ends_at = datetime('now', '+29 days'),"
            " grace_until = datetime('now', '+36 days')")
    tok, _device_id = _registered("p2-paths@example.com")
    r = client.get("/api/v1/characters/HK01", headers=_auth(tok))
    body = r.json()
    assert body["unlocked"] is False
    assert body["unlock_state"] == "locked"
    assert body["can_open_now"] is False
    paths = body["open_paths"]
    assert paths["points_threshold"] is None  # not archive: no points hint
    assert paths["points_remaining"] is None
    assert paths["member_choice"] is False
    assert paths["premium_all_open"] is False


def _archive_all_issues():
    """Monthly issue: member choice redeems archive pen pals;
    current/grace listing already grants writing. Move the
    seeded inaugural issue into the past for choice tests."""
    with database.connect() as conn:
        conn.execute(
            "UPDATE issues SET starts_at = '2020-01-01T00:00:00+08:00',"
            " ends_at = '2020-02-01T00:00:00+08:00',"
            " grace_until = '2020-02-08T00:00:00+08:00'")


def test_member_choice_open_and_never_relock():
    _archive_all_issues()
    tok, device_id = _registered("p2-member@example.com")
    # Free: explicit refusal code.
    r = client.post("/api/v1/unlocks/HK01/open", headers=_auth(tok))
    assert r.status_code == 403
    assert r.json()["code"] == "member_required_for_early_open"
    # Member: choose any locked pen pal, out of queue order.
    _subscribe(device_id, "member")
    r = client.get("/api/v1/characters/HK01", headers=_auth(tok))
    assert r.json()["can_open_now"] is True
    r = client.post("/api/v1/unlocks/HK01/open", headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["unlocked"] is True
    assert r.json()["unlock_source"] == "member_ticket"
    # Ticket redeem is permanent, even if membership ends unwritten.
    _expire(device_id, "member")
    r = client.get("/api/v1/characters/HK01", headers=_auth(tok))
    assert r.json()["unlocked"] is True


def test_premium_all_open_and_communicated_never_relocks():
    tok, device_id = _registered("p2-premium@example.com")
    _subscribe(device_id, "premium")
    r = client.get("/api/v1/characters", headers=_auth(tok))
    assert all(c["unlocked"] for c in r.json())
    assert len(r.json()) == 21
    # Write to a queue-tail pen pal while premium.
    r = client.post("/api/v1/letters", headers=_auth(tok), json={
        "character_id": "TW02", "text": "你好，台中的朋友。"})
    assert r.status_code == 201, r.text
    # Premium ends: TW02 (written to) stays open, others re-lock.
    _expire(device_id, "premium")
    r = client.get("/api/v1/characters/TW02", headers=_auth(tok))
    assert r.json()["unlocked"] is True
    r = client.get("/api/v1/characters/HK01", headers=_auth(tok))
    assert r.json()["unlocked"] is False


def test_can_open_now_reflects_member_choice_quota():
    """Round 2 C: can_open_now / open_paths.member_choice follow
    member_choice_remaining — member at 0 cannot open, premium is
    not limited by the member quota, already-open is always
    False."""
    char = {"id": "HK01", "unlocked_by_default": False}

    def fields(plan, unlocked, remaining):
        return _character_unlock_fields(char, {
            "plan": plan, "tier": tier_for(plan),
            "unlocked": {"HK01"} if unlocked else set(),
            "sources": {}, "communicated": set(),
            "entitled": [], "points": 0,
            "member_choice_remaining": remaining,
            # Published (archive) pen pal: unpublished/retired
            # have no choice path at all (monthly-issue review).
            "issue_status": {"HK01": {"issue_status": "archive"}},
        })

    for remaining in (2, 1):
        f = fields("member", False, remaining)
        assert f["can_open_now"] is True
        assert f["open_paths"]["member_choice"] is True
        assert f["open_paths"]["member_choice_remaining"] == remaining
    f = fields("member", False, 0)
    assert f["can_open_now"] is False
    assert f["open_paths"]["member_choice"] is False
    assert f["open_paths"]["member_choice_remaining"] == 0
    # Already open: no choice needed, whatever the quota.
    f = fields("member", True, 2)
    assert f["can_open_now"] is False
    assert f["open_paths"]["member_choice"] is False
    # Premium is not bound by the member quota (a theoretically
    # still-locked pen pal could open at remaining=0); in
    # practice premium has everyone open, which turns it off.
    f = fields("premium", False, 0)
    assert f["can_open_now"] is True
    assert f["open_paths"]["member_choice"] is True
    f = fields("premium", True, 0)
    assert f["can_open_now"] is False
    assert f["open_paths"]["member_choice"] is False
    # Free never gets the choice path.
    f = fields("free", False, 2)
    assert f["can_open_now"] is False
    assert f["open_paths"]["member_choice"] is False


def test_open_already_unlocked_writes_no_choice_row_or_quota():
    """Round 2 C: re-opening an already-open pen pal (default /
    _archive_all_issues()
    points / communicated / earlier member choice) returns it
    as-is — no member_choice row, no quota consumed — even when
    the quota is exhausted."""
    tok, device_id = _registered("p2-reopen@example.com")
    _subscribe(device_id, "member")
    # Default-open, twice.
    for _ in range(2):
        r = client.post("/api/v1/unlocks/US01/open", headers=_auth(tok))
        assert r.status_code == 200, r.text
        assert r.json()["unlock_source"] == "default"
        assert r.json()["can_open_now"] is False
        assert r.json()["open_paths"]["member_choice"] is False
    assert "US01" not in database.unlock_sources(device_id)
    assert database.member_choice_remaining(device_id) == 1
    # Points-granted.
    database.grant_unlock(device_id, "UK02", "points_or_referral")
    r = client.post("/api/v1/unlocks/UK02/open", headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["unlock_source"] == "points_or_referral"
    assert database.member_choice_remaining(device_id) == 1
    # Communicated (written to, no unlock row).
    database.create_user_letter(
        device_id, "CA02", "你好。", "2999-01-01", False)
    r = client.post("/api/v1/unlocks/CA02/open", headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["unlocked"] is True
    assert "CA02" not in database.unlock_sources(device_id)
    assert database.member_choice_remaining(device_id) == 1
    # Locked pen pal advertises the remaining quota exactly.
    r = client.get("/api/v1/characters/US02", headers=_auth(tok))
    assert r.json()["can_open_now"] is True
    assert r.json()["open_paths"]["member_choice"] is True
    assert r.json()["open_paths"]["member_choice_remaining"] == 1
    # Spend the one initial ticket; next accrues after 30 days.
    for cid, left in (("US02", 0),):
        r = client.post(f"/api/v1/unlocks/{cid}/open", headers=_auth(tok))
        assert r.status_code == 200, r.text
        assert r.json()["open_paths"]["member_choice_remaining"] == left
    # At remaining=0 a still-locked pen pal cannot open now.
    r = client.get("/api/v1/characters/US03", headers=_auth(tok))
    assert r.json()["can_open_now"] is False
    assert r.json()["open_paths"]["member_choice"] is False
    assert r.json()["open_paths"]["member_choice_remaining"] == 0
    r = client.post("/api/v1/unlocks/US03/open", headers=_auth(tok))
    assert r.status_code == 403
    assert r.json()["code"] == "member_choice_quota_exceeded"
    # ...but already-open pen pals still return fine, quota-free.
    r = client.post("/api/v1/unlocks/US02/open", headers=_auth(tok))
    assert r.status_code == 200, r.text
    r = client.post("/api/v1/unlocks/US01/open", headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert "US01" not in database.unlock_sources(device_id)
    assert database.member_choice_opens_last_30d(device_id) == 0
    assert database.member_choice_remaining(device_id) == 0


def test_open_premium_and_free_already_open_writes_no_choice_row():
    """Round 2 C: premium opening an (already all-open) pen pal
    writes no premium_choice row; free opening a default-open
    pen pal likewise returns it without a row."""
    tok, device_id = _registered("p2-reopen-premium@example.com")
    _subscribe(device_id, "premium")
    for _ in range(2):
        r = client.post("/api/v1/unlocks/HK01/open", headers=_auth(tok))
        assert r.status_code == 200, r.text
        assert r.json()["unlocked"] is True
        assert r.json()["unlock_source"] == "premium"
        assert r.json()["can_open_now"] is False
        assert r.json()["open_paths"]["member_choice"] is False
        assert r.json()["open_paths"]["premium_all_open"] is True
    assert "HK01" not in database.unlock_sources(device_id)
    assert database.member_choice_remaining(device_id) == 0  # premium: no tickets, archive unlimited

    tok, device_id = _registered("p2-reopen-free@example.com")
    r = client.post("/api/v1/unlocks/US01/open", headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["unlock_source"] == "default"
    assert "US01" not in database.unlock_sources(device_id)


def test_membership_fields_distinguish_open_vs_active():
    tok, device_id = _registered("p2-fields@example.com")
    r = client.get("/api/v1/membership/status", headers=_auth(tok))
    assert r.json()["can_choose_open"] is False
    assert r.json()["all_characters_open"] is False
    assert r.json()["max_active_characters"] is None
    _subscribe(device_id, "member")
    r = client.get("/api/v1/membership/status", headers=_auth(tok))
    assert r.json()["can_choose_open"] is True
    assert r.json()["all_characters_open"] is False
    assert r.json()["max_active_characters"] is None  # unlimited
    r = client.get("/api/v1/billing/entitlement", headers=_auth(tok))
    assert r.json()["can_choose_open"] is True
    assert r.json()["all_characters_open"] is False
    r = client.get("/api/v1/unlocks", headers=_auth(tok))
    assert r.json()["plan"] == "member"
    assert r.json()["can_choose_open"] is True
    assert len(r.json()["thresholds"]["points"]) >= 15


# ---------- region ----------

def test_region_system_report_then_user_wins():
    r = client.post("/api/v1/auth/device", json={
        "device_id": "p2-region-anon", "region_country": "cn",
        "region_state": "河南"})
    assert r.status_code == 200, r.text
    assert database.device_region("p2-region-anon")["region_country"] == "CN"
    # A later system report does not overwrite the filled region.
    client.post("/api/v1/auth/device", json={
        "device_id": "p2-region-anon", "region_country": "US",
        "region_state": "Ohio"})
    assert database.device_region("p2-region-anon")["region_country"] == "CN"

    tok, device_id = _registered("p2-region@example.com")
    r = client.patch("/api/v1/auth/region", headers=_auth(tok), json={
        "region_country": "US", "region_state": "Ohio"})
    assert r.status_code == 200, r.text
    assert r.json()["region_country"] == "US"
    assert r.json()["region_state"] == "Ohio"
    assert r.json()["region_source"] == "user"
    # System report never overwrites a user setting.
    database.set_device_region(device_id, "CN", "河南", source="system")
    assert database.device_region(device_id)["region_country"] == "US"
    # Malformed country is refused with a stable code.
    r = client.patch("/api/v1/auth/region", headers=_auth(tok), json={
        "region_country": "USA", "region_state": None})
    assert r.status_code == 422 or r.json().get("code") == "invalid_region"
    # Clearing works and sticks.
    r = client.patch("/api/v1/auth/region", headers=_auth(tok), json={
        "region_country": None, "region_state": None})
    assert r.status_code == 200
    assert r.json()["region_country"] is None
