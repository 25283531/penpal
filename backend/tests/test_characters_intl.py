"""International character cast — run with: python -m pytest tests/ -q

The domestic P01-P20 cast is deleted. The new cast is 21 characters:
US01-US06, UK01-UK03, CA01-CA03, AU01-AU03, SG01-SG02, TW01-TW02,
HK01, plus AI01 (Ari, explicitly an AI: no age, abstract avatar
pending). Six are unlocked by default (US01, UK01, CA01, AU01, SG01,
AI01); the other 15 unlock in UNLOCK_ORDER. Photos are final/ready (accepted 2026-12-20); files ship in
the image under app/static/photos/<id>/.

Region ordering: each human carries region_weights (own region is the
top weight 2, a secondary region is 1); Ari is global. The list
endpoint accepts ?region=XX and sorts top-weighted first, then the
rest in archive order, with Ari last — nobody is hidden.
"""
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-intl-test-")
os.environ["JWT_SECRET"] = "test-secret"

from fastapi.testclient import TestClient  # noqa: E402

from app import database  # noqa: E402
from app.characters import BY_ID, CHARACTERS, UNLOCK_ORDER  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)

ARCHIVE_ORDER = [
    "US01", "US02", "US03", "US04", "US05", "US06",
    "UK01", "UK02", "UK03", "CA01", "CA02", "CA03",
    "AU01", "AU02", "AU03", "SG01", "SG02",
    "TW01", "TW02", "HK01", "AI01",
]
DEFAULT_UNLOCKED = ["US01", "UK01", "CA01", "AU01", "SG01", "AI01"]
EXPECTED_UNLOCK_ORDER = [
    "US02", "US03", "US04", "US05", "US06",
    "UK02", "UK03", "CA02", "CA03", "AU02", "AU03",
    "SG02", "TW01", "TW02", "HK01",
]
REGIONS = ("US", "UK", "CA", "AU", "SG", "TW", "HK")


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _new_device(device_id: str) -> str:
    r = client.post("/api/v1/auth/device",
                    json={"device_id": device_id, "birth_date": "1990-01-01"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _grant_referral_unlocks(device_id: str, count: int) -> None:
    # Seed HISTORICAL successful referrals directly: since prelaunch
    # A2 the recording path (correctly) rejects nonexistent referred
    # devices and caps new registrations per day, so 50 referrals
    # can no longer be registered in one instant through it. The
    # unlock-count assertions below are unchanged; the recording
    # rules themselves are covered in test_prelaunch_a2_input.py.
    with database.connect() as conn:
        for i in range(count):
            referred = f"intl-ref-{device_id}-{i}"
            conn.execute(
                "INSERT OR IGNORE INTO referrals (inviter_device_id,"
                " referred_device_id, successful, created_at)"
                " VALUES (?, ?, 1, '2026-01-01T00:00:00+00:00')",
                (device_id, referred))
    assert database.referral_count(device_id) == count


def test_seed_is_21_intl_characters_in_archive_order():
    assert len(CHARACTERS) == 21
    assert [c["id"] for c in CHARACTERS] == ARCHIVE_ORDER
    assert set(BY_ID) == set(ARCHIVE_ORDER)
    # No domestic-cast leftovers.
    assert not any(cid.startswith("P") for cid in BY_ID)
    assert UNLOCK_ORDER == EXPECTED_UNLOCK_ORDER
    assert len(UNLOCK_ORDER) == 15
    assert [c["id"] for c in CHARACTERS if c["unlocked_by_default"]] == \
        DEFAULT_UNLOCKED
    # Default + unlock order partition the cast exactly.
    assert sorted(DEFAULT_UNLOCKED + UNLOCK_ORDER) == sorted(ARCHIVE_ORDER)


def test_seed_fields_complete_and_photos_all_ready():
    life_histories = set()
    for cid in ARCHIVE_ORDER:
        c = BY_ID[cid]
        assert isinstance(c["name"], str) and c["name"].strip(), cid
        for field in ("personality", "appearance", "writing_style",
                      "boundaries", "life_history", "motto"):
            assert isinstance(c[field], str) and c[field].strip(), (cid, field)
        for field in ("hobbies", "topics"):
            assert isinstance(c[field], list) and len(c[field]) >= 3, (cid, field)
            assert all(isinstance(x, str) and x for x in c[field]), (cid, field)
        life_histories.add(c["life_history"])
        assert c["is_ai"] is True, cid
        assert c["unlocked_by_default"] is (cid in DEFAULT_UNLOCKED), cid
        # Final photos ready: avatar URL + life/work slots, labelled AI.
        assert c["photo_url"] == f"/static/photos/{cid}/avatar.jpg", cid
        assert c["photo_status"] == "ready", cid
        photos = c.get("photos") or []
        assert len(photos) == (2 if cid == "AI01" else 3), cid
        for p in photos:
            assert p["photo_url"].startswith(f"/static/photos/{cid}/"), cid
            assert p["is_placeholder"] is False, cid
        if cid == "AI01":
            continue
        assert isinstance(c["age"], int) and c["age"] >= 18, cid
        assert c["gender"] in ("male", "female"), cid
        assert isinstance(c["occupation"], str) and c["occupation"].strip(), cid
        assert isinstance(c["city"], str) and c["city"].strip(), cid
        # Seed round-trips through the DB unchanged.
        db_c = database.get_character(cid)
        assert db_c is not None, cid
        assert db_c["life_history"] == c["life_history"], cid
        assert db_c["photo_url"] == f"/static/photos/{cid}/avatar.jpg", cid
        assert db_c["photo_status"] == "ready", cid
        assert db_c["unlocked_by_default"] is (cid in DEFAULT_UNLOCKED), cid
    assert len(life_histories) == 21  # nobody shares a life history


def test_ai01_ari_is_explicitly_ai_with_no_age():
    ari = BY_ID["AI01"]
    assert ari["name"] == "Ari"
    assert ari["age"] is None
    assert ari["is_ai"] is True
    assert ari["unlocked_by_default"] is True
    # Explicitly an AI in the user-facing copy, not a human persona.
    copy = " ".join(str(ari.get(f) or "") for f in
                    ("occupation", "motto", "personality", "appearance",
                     "life_history"))
    assert "AI" in copy
    # Abstract avatar ready like everyone else.
    assert ari["photo_url"] == "/static/photos/AI01/avatar.jpg"
    assert ari["photo_status"] == "ready"
    db_ari = database.get_character("AI01")
    assert db_ari is not None and db_ari["age"] is None


def test_region_weights_top2_secondary1_ari_global():
    for cid in ARCHIVE_ORDER:
        weights = BY_ID[cid].get("region_weights")
        assert isinstance(weights, dict) and weights, cid
        if cid == "AI01":
            assert "global" in weights, weights
            continue
        assert set(weights) <= set(REGIONS), (cid, weights)
        assert all(w in (0, 1, 2) for w in weights.values()), (cid, weights)
        # Own region is the top weight (2); any secondary is 1.
        own_region = cid[:2]
        assert weights.get(own_region) == 2, (cid, weights)
        assert max(weights.values()) == 2, (cid, weights)


def test_characters_endpoint_21_default_six_unlocked():
    tok = _new_device("intl-api-device-001")
    r = client.get("/api/v1/characters", headers=_auth(tok))
    assert r.status_code == 200
    chars = r.json()
    assert [c["id"] for c in chars] == ARCHIVE_ORDER
    for c in chars:
        assert c["unlocked"] is (c["id"] in DEFAULT_UNLOCKED), c["id"]
        assert c["photo_url"] == f"/static/photos/{c['id']}/avatar.jpg", c["id"]
        assert c["photo_status"] == "ready", c["id"]
        # Public view never leaks the fixed life history or boundaries.
        assert "life_history" not in c, c["id"]
        assert "boundaries" not in c, c["id"]
    by_id = {c["id"]: c for c in chars}
    assert by_id["AI01"]["age"] is None
    assert by_id["AI01"]["name"] == "Ari"
    r = client.get("/api/v1/characters/HK01", headers=_auth(tok))
    assert r.status_code == 200
    assert r.json()["unlocked"] is False
    assert r.json()["photo_url"].endswith("/avatar.jpg")
    assert r.json()["photo_status"] == "ready"


def _expected_region_order(region: str) -> list[str]:
    humans = [cid for cid in ARCHIVE_ORDER if cid != "AI01"]
    humans.sort(key=lambda cid: (
        -(BY_ID[cid].get("region_weights") or {}).get(region, 0),
        ARCHIVE_ORDER.index(cid),
    ))
    return humans + ["AI01"]  # Ari (global) always last


def test_region_sorting_top_first_ari_last_nobody_hidden():
    tok = _new_device("intl-region-device-001")
    for region in REGIONS:
        r = client.get("/api/v1/characters", params={"region": region},
                       headers=_auth(tok))
        assert r.status_code == 200, (region, r.text)
        ids = [c["id"] for c in r.json()]
        assert len(ids) == 21, region  # sorting only, nobody hidden
        assert set(ids) == set(ARCHIVE_ORDER), region
        assert ids[-1] == "AI01", region
        assert ids == _expected_region_order(region), region
    # Spot checks: weight-2 people lead, in archive order (several
    # characters share the top weight for HK, SG01 earliest).
    r = client.get("/api/v1/characters", params={"region": "HK"},
                   headers=_auth(tok))
    assert [c["id"] for c in r.json()[:4]] == ["SG01", "TW01", "TW02", "HK01"]
    r = client.get("/api/v1/characters", params={"region": "US"},
                   headers=_auth(tok))
    assert [c["id"] for c in r.json()[:6]] == \
        ["US01", "US02", "US03", "US04", "US05", "US06"]


def test_new_device_default_unlocked_is_the_six():
    device_id = "intl-default-device-001"
    _new_device(device_id)
    assert database.unlocked_character_ids(device_id) == DEFAULT_UNLOCKED


def test_unlock_order_first_slot_grants_us02():
    device_id = "intl-unlock-one-001"
    _new_device(device_id)
    for i in range(100):
        database.award_point(device_id, "write", ref_id=f"intlw{i}")
    entitled = database.evaluate_unlocks(device_id)
    assert entitled == ["US02"]
    assert set(database.unlocked_character_ids(device_id)) == \
        set(DEFAULT_UNLOCKED) | {"US02"}


def test_all_seven_slots_reach_uk03_and_rest_stay_locked():
    device_id = "intl-unlock-all-001"
    _new_device(device_id)
    for i in range(300):
        database.award_point(device_id, "write", ref_id=f"intla{i}")
    assert database.points_unlocks(database.points_balance(device_id)) == 2
    _grant_referral_unlocks(device_id, 50)
    assert database.referral_unlocks(database.referral_count(device_id)) == 5
    entitled = database.evaluate_unlocks(device_id)
    assert entitled == EXPECTED_UNLOCK_ORDER[:7]
    unlocked = set(database.unlocked_character_ids(device_id))
    assert unlocked == set(DEFAULT_UNLOCKED) | set(EXPECTED_UNLOCK_ORDER[:7])
    for cid in EXPECTED_UNLOCK_ORDER[7:]:
        assert cid not in unlocked, cid
    # P2: points tiers cover all 15 alone (300 pts + 50 referrals
    # still entitles 7 here; the rest open at higher tiers/member).
    assert database.points_unlocks(10 ** 9) == 15
    assert len(database.POINTS_UNLOCK_THRESHOLDS) == 15
    assert database.referral_unlocks(10 ** 9) == 5


def test_old_db_missing_locked_rows_regains_them_on_startup(tmp_path):
    """Simulate a DB that only has the default six: re-running
    init_db() must INSERT the missing locked rows; existing rows are
    refreshed from the seed (seed is the source of truth)."""
    from app.config import settings

    old_data, old_db = settings.DATA_DIR, settings.DB_PATH
    try:
        settings.DATA_DIR = tmp_path
        settings.DB_PATH = tmp_path / "penpal.db"
        database.init_db()
        with database.connect() as conn:
            conn.execute(
                "DELETE FROM characters WHERE id NOT IN (%s)"
                % ",".join("?" * len(DEFAULT_UNLOCKED)),
                DEFAULT_UNLOCKED)
            # Simulate a pre-photos DB row: pending status triggers the
            # seed backfill (motto + final photo URLs) on next startup.
            conn.execute(
                "UPDATE characters SET motto = ?, photo_status = 'pending',"
                " photo_url = NULL WHERE id = 'US01'",
                ("sentinel-motto-keep-me",))
        assert database.get_character("US02") is None
        database.init_db()  # startup seed on the old DB
        for cid in EXPECTED_UNLOCK_ORDER:
            assert database.get_character(cid) is not None, cid
            assert database.get_character(cid)["name"] == BY_ID[cid]["name"], cid
        us01 = database.get_character("US01")
        assert us01["motto"] == BY_ID["US01"]["motto"]  # seed refresh
        assert us01["life_history"] == BY_ID["US01"]["life_history"]
        assert len(database.list_characters()) == 21
    finally:
        settings.DATA_DIR, settings.DB_PATH = old_data, old_db
