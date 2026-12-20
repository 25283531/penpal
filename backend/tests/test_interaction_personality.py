"""interaction_personality: long-term interaction constraint field.

Seed values for the 21 international characters, context injection, admin view/edit, and
seed fallback when an admin override is cleared.
"""
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-ip-test-")
os.environ["JWT_SECRET"] = "test-secret"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import admin, database, llm  # noqa: E402
from app.characters import CHARACTERS  # noqa: E402
from app.context import build_reply_context, build_reply_context_dict  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)


def test_seed_values_present_unique():
    assert len(CHARACTERS) == 21
    values = [c["interaction_personality"] for c in CHARACTERS]
    assert all(v and len(v) >= 20 for v in values)
    assert len(set(values)) == 21  #互不重复


def test_db_rows_carry_field():
    for c in database.list_characters():
        assert c["interaction_personality"]
    us01 = [c for c in CHARACTERS if c["id"] == "US01"][0]
    assert database.get_character("US01")["interaction_personality"] == \
        us01["interaction_personality"]


def test_context_injection():
    # Injected at the system-prompt tail (recency weight), exactly
    # once — no longer duplicated in the per-user context.
    us01 = [c for c in CHARACTERS if c["id"] == "US01"][0]
    prompt = llm.build_system_prompt(database.get_character("US01"), "zh-Hans")
    assert "【交流行为特征（长期约束" in prompt
    assert prompt.count(us01["interaction_personality"]) == 1
    ctx = build_reply_context("ip-device-1", "US01")
    assert us01["interaction_personality"] not in ctx
    d = build_reply_context_dict("ip-device-1", "US01")
    assert d["interaction_personality"] == \
        us01["interaction_personality"]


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
    assert len(rows) == 21
    assert all(row["interaction_personality"] for row in rows)

    r = admin_client.put(
        "/api/v1/admin/characters/UK01/interaction-personality",
        json={"text": "测试型：先问一句近况再聊正事。"})
    assert r.status_code == 200, r.text
    assert "测试型" in llm.build_system_prompt(
        database.get_character("UK01"), "zh-Hans")

    # Clearing the override falls back to the seed value.
    r = admin_client.put(
        "/api/v1/admin/characters/UK01/interaction-personality",
        json={"text": ""})
    assert r.status_code == 200
    seed = [c for c in CHARACTERS if c["id"] == "UK01"][0]
    assert r.json()["interaction_personality"] == \
        seed["interaction_personality"]

    r = admin_client.put(
        "/api/v1/admin/characters/XX99/interaction-personality",
        json={"text": "x"})
    assert r.status_code == 404


def test_admin_requires_login():
    fresh = TestClient(app)
    assert fresh.get("/api/v1/admin/characters").status_code == 401
