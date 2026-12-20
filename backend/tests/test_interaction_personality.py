"""interaction_personality: long-term interaction constraint field.

Seed values for P01-P20, context injection, admin view/edit, and
seed fallback when an admin override is cleared.
"""
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-ip-test-")
os.environ["JWT_SECRET"] = "test-secret"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import admin, database  # noqa: E402
from app.characters import CHARACTERS  # noqa: E402
from app.context import build_reply_context, build_reply_context_dict  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)


def test_seed_values_present_unique():
    assert len(CHARACTERS) == 20
    values = [c["interaction_personality"] for c in CHARACTERS]
    assert all(v and len(v) >= 20 for v in values)
    assert len(set(values)) == 20  #互不重复


def test_db_rows_carry_field():
    for c in database.list_characters():
        assert c["interaction_personality"]
    assert database.get_character("P01")["interaction_personality"] == \
        CHARACTERS[0]["interaction_personality"]


def test_context_injection():
    ctx = build_reply_context("ip-device-1", "P01")
    assert "【交流行为特征（长期约束）】" in ctx
    assert CHARACTERS[0]["interaction_personality"] in ctx
    d = build_reply_context_dict("ip-device-1", "P01")
    assert d["interaction_personality"] == \
        CHARACTERS[0]["interaction_personality"]


@pytest.fixture()
def admin_client():
    database.set_setting("admin.password_hash",
                         admin.hash_password("ip-test-password"))
    r = client.post("/api/v1/admin/login",
                    json={"password": "ip-test-password"})
    assert r.status_code == 200, r.text
    yield client
    database.set_setting("admin.password_hash", "")
    with database.connect() as conn:
        conn.execute("DELETE FROM admin_sessions")


def test_admin_view_and_edit(admin_client):
    r = admin_client.get("/api/v1/admin/characters")
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 20
    assert all(row["interaction_personality"] for row in rows)

    r = admin_client.put(
        "/api/v1/admin/characters/P02/interaction-personality",
        json={"text": "测试型：先问一句近况再聊正事。"})
    assert r.status_code == 200, r.text
    assert "测试型" in build_reply_context("ip-device-2", "P02")

    # Clearing the override falls back to the seed value.
    r = admin_client.put(
        "/api/v1/admin/characters/P02/interaction-personality",
        json={"text": ""})
    assert r.status_code == 200
    seed = [c for c in CHARACTERS if c["id"] == "P02"][0]
    assert r.json()["interaction_personality"] == \
        seed["interaction_personality"]

    r = admin_client.put(
        "/api/v1/admin/characters/P99/interaction-personality",
        json={"text": "x"})
    assert r.status_code == 404


def test_admin_requires_login():
    fresh = TestClient(app)
    assert fresh.get("/api/v1/admin/characters").status_code == 401
