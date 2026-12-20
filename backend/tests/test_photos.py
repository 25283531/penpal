"""Photos pending for the international cast — python -m pytest tests/ -q

All 21 characters (US01-US06, UK01-UK03, CA01-CA03, AU01-AU03,
SG01-SG02, TW01-TW02, HK01, AI01) ship with photo_status "pending",
photo_url None and placeholder photo slots: no real photo file exists
yet, so the API must never hand out a photo URL (and the old domestic
cast's static paths are not referenced). Unknown static paths 404,
and re-running init_db() on a pending DB keeps it pending with
placeholders restored.
"""
import json
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-photos-test-")
os.environ["JWT_SECRET"] = "test-secret"

from fastapi.testclient import TestClient  # noqa: E402

from app.characters import placeholder_photos  # noqa: E402
from app.main import app  # noqa: E402
from app import database  # noqa: E402

database.init_db()
client = TestClient(app)

ALL_IDS = {
    "US01", "US02", "US03", "US04", "US05", "US06",
    "UK01", "UK02", "UK03", "CA01", "CA02", "CA03",
    "AU01", "AU02", "AU03", "SG01", "SG02",
    "TW01", "TW02", "HK01", "AI01",
}


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _new_device(device_id: str) -> str:
    r = client.post("/api/v1/auth/device", json={"device_id": device_id, "birth_date": "1990-01-01"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_all_21_characters_photo_pending_placeholders():
    tok = _new_device("photos-device-001")
    r = client.get("/api/v1/characters", headers=_auth(tok))
    assert r.status_code == 200
    chars = {c["id"]: c for c in r.json()}
    assert set(chars) == ALL_IDS
    for cid, c in chars.items():
        assert c["photo_status"] == "pending", cid
        assert c["photo_url"] is None, cid
        assert len(c["photos"]) == 3, cid
        for p in c["photos"] + (c.get("candid_photos") or []):
            assert p["photo_url"] is None, cid
            assert p["is_placeholder"] is True, cid
            assert p["label"] == "AI 生成 · 虚拟人物", cid
    # Detail endpoint agrees (Ari's abstract avatar is pending too).
    r = client.get("/api/v1/characters/AI01", headers=_auth(tok))
    assert r.status_code == 200
    assert r.json()["photo_status"] == "pending"
    assert r.json()["photo_url"] is None


def test_photo_404s():
    # No photo files exist for the new cast yet.
    assert client.get("/static/photos/US01/avatar.jpg").status_code == 404
    assert client.get("/static/photos/AI01/avatar.jpg").status_code == 404
    assert client.get("/static/photos/XX99/avatar.jpg").status_code == 404
    assert client.get("/static/photos/US01/avatar.png").status_code == 404
    assert client.get("/static/photos/US01/does-not-exist.jpg").status_code == 404
    # (A literal ".." segment is normalized away by the HTTP client
    # before it reaches the server, so it is not asserted here; the
    # filename allowlist + is_file check still guard the server side.)


def test_pending_db_stays_pending_on_restart(tmp_path):
    """A DB seeded with pending photos must stay pending after a fresh
    init_db(): startup backfill restores placeholder slots, it never
    invents a ready photo URL."""
    from app.config import settings

    old_data, old_db = settings.DATA_DIR, settings.DB_PATH
    try:
        settings.DATA_DIR = tmp_path
        settings.DB_PATH = tmp_path / "penpal.db"
        database.init_db()  # seeds pending placeholders
        with database.connect() as conn:
            conn.execute(
                "UPDATE characters SET photo_url = NULL, photo_status = 'pending',"
                " photos = ?, candid_photos = NULL WHERE id = 'US01'",
                (json.dumps(placeholder_photos(), ensure_ascii=False),),
            )
        row = conn.execute(
            "SELECT photo_url, photo_status FROM characters WHERE id = 'US01'"
        ).fetchone()
        assert row[0] is None and row[1] == "pending"
        database.init_db()  # startup backfill
        healed = database.get_character("US01")
        assert healed["photo_url"] is None
        assert healed["photo_status"] == "pending"
        assert len(healed["photos"]) == 3
        assert all(p["photo_url"] is None for p in healed["photos"])
        assert all(p["is_placeholder"] is True for p in healed["photos"])
    finally:
        settings.DATA_DIR, settings.DB_PATH = old_data, old_db
