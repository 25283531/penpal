"""Review2 (ChatGPT) fixes: per-user photo authorization.

A signed life-photo URL forwarded to another user must grant
nothing: no token -> 401, other user's token -> 403, entitled
user -> 200 with Cache-Control: private. Avatar stays public.
"""
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-review2-test-")
os.environ["JWT_SECRET"] = "test-secret"

from fastapi.testclient import TestClient  # noqa: E402

from app import database  # noqa: E402
from app.main import _sign_photo_url, app  # noqa: E402

database.init_db()
client = TestClient(app)


def _device(device_id: str) -> str:
    r = client.post("/api/v1/auth/device",
                    json={"device_id": device_id,
                          "birth_date": "1990-01-01"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_signed_photo_url_not_transferable_across_users():
    owner = _device("review2-owner")
    other = _device("review2-other")
    # Owner has life1 enclosed; other has nothing.
    with database.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO enclosed_photos"
            " (device_id, character_id, photo_id, created_at)"
            " VALUES (?, 'US01', 'US01:life1', '2026-12-21T00:00:00+00:00')",
            ("review2-owner",))
        conn.commit()
    url = _sign_photo_url("/static/photos/US01/life1.jpg")
    # No token: forwarded link alone grants nothing.
    assert client.get(url).status_code == 401
    # Other user's token: layer not open for them.
    r = client.get(url, headers=_auth(other))
    assert r.status_code == 403, r.text
    # Entitled owner: 200, private cache.
    r = client.get(url, headers=_auth(owner))
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"].startswith("private")
    # Unsigned guess still 403 even for the owner.
    r = client.get("/static/photos/US01/life1.jpg", headers=_auth(owner))
    assert r.status_code == 403
    # Avatar remains public.
    r = client.get("/static/photos/US01/avatar.jpg")
    assert r.status_code == 200
    assert r.headers["cache-control"].startswith("public")
