"""Final photos for the international cast — python -m pytest tests/ -q

All 21 characters (US01-US06, UK01-UK03, CA01-CA03, AU01-AU03,
SG01-SG02, TW01-TW02, HK01, AI01) ship with photo_status "ready" and /static/photos/<id>/ URLs backed
by files in the image (83 final photos, accepted 2026-12-20).
Unknown static paths 404, and re-running init_db() on a pending DB
heals it to ready.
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


def test_all_21_characters_photo_ready():
    tok = _new_device("photos-device-001")
    r = client.get("/api/v1/characters", headers=_auth(tok))
    assert r.status_code == 200
    chars = {c["id"]: c for c in r.json()}
    assert set(chars) == ALL_IDS
    for cid, c in chars.items():
        assert c["photo_status"] == "ready", cid
        assert c["photo_url"] == f"/static/photos/{cid}/avatar.jpg", cid
        assert len(c["photos"]) == (2 if cid == "AI01" else 3), cid
        # P2 layered photos: a fresh user has opened no layer yet, so
        # life-photo URLs are withheld (avatar stays public) and the
        # layer state says when each photo travels with a reply.
        for p in c["photos"]:
            assert p["photo_url"] is None, cid
            assert p["opened"] is False, cid
            assert p["is_placeholder"] is False, cid
            assert p["label"] in ("AI 生成 · 虚拟人物", "AI 数字知己"), cid
        assert [l["required_replies"] for l in c["photo_layers"]] == (
            [2, 5] if cid == "AI01" else [2, 5, 9]), cid
    # Detail endpoint agrees (Ari's abstract avatar is ready too).
    r = client.get("/api/v1/characters/AI01", headers=_auth(tok))
    assert r.status_code == 200
    assert r.json()["photo_status"] == "ready"
    assert r.json()["photo_url"] == "/static/photos/AI01/avatar.jpg"


def test_photo_404s():
    # Final photos serve 200; unknown paths still 404.
    assert client.get("/static/photos/US01/avatar.jpg").status_code == 200
    # P2: life photos need a signed URL (handed out once the layer is
    # open for that user); guessing the path is refused.
    r = client.get("/static/photos/US01/life3.jpg")
    assert r.status_code == 403
    assert r.json()["code"] == "photo_locked"
    assert client.get("/static/photos/AI01/avatar.jpg").status_code == 200
    assert client.get("/static/photos/AI01/life3.jpg").status_code == 404
    assert client.get("/static/photos/XX99/avatar.jpg").status_code == 404
    assert client.get("/static/photos/US01/avatar.png").status_code == 404
    assert client.get("/static/photos/US01/does-not-exist.jpg").status_code == 404
    # (A literal ".." segment is normalized away by the HTTP client
    # before it reaches the server, so it is not asserted here; the
    # filename allowlist + is_file check still guard the server side.)


def test_pending_db_heals_to_ready_on_restart(tmp_path):
    """A DB seeded when photos were pending heals to ready after a
    fresh init_db(): startup backfill writes the final photo URLs."""
    from app.config import settings

    old_data, old_db = settings.DATA_DIR, settings.DB_PATH
    try:
        settings.DATA_DIR = tmp_path
        settings.DB_PATH = tmp_path / "penpal.db"
        database.init_db()  # seeds ready photos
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
        assert healed["photo_url"] == "/static/photos/US01/avatar.jpg"
        assert healed["photo_status"] == "ready"
        assert len(healed["photos"]) == 3
        assert all(p["photo_url"] for p in healed["photos"])
        assert all(p["is_placeholder"] is False for p in healed["photos"])
    finally:
        settings.DATA_DIR, settings.DB_PATH = old_data, old_db
