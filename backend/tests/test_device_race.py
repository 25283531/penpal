"""POST /auth/device idempotency under concurrent first registration.

Production 2026-12-28: two near-simultaneous /auth/device calls for
the same new device_id both passed the existence check, then the
loser's INSERT hit the devices.device_id UNIQUE constraint -> 500.
Registration must be idempotent: every concurrent caller succeeds
and sees the same single row.
"""
import os
import tempfile
import threading

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-device-race-test-")
os.environ["JWT_SECRET"] = "test-secret"
for k in ("DASHSCOPE_API_KEY", "HUNYUAN_API_KEY", "SILICONFLOW_API_KEY",
          "ZHIPU_API_KEY", "GENERIC_LLM_API_KEY"):
    os.environ.pop(k, None)

from fastapi.testclient import TestClient  # noqa: E402

from app import database  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)


def test_concurrent_get_or_create_same_device():
    results, errors = [], []

    def worker():
        try:
            results.append(database.get_or_create_device(
                "race-dev-1", birth_date="1990-01-01"))
        except Exception as e:  # noqa: BLE001 - collected for assert
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(results) == 8
    assert {r["device_id"] for r in results} == {"race-dev-1"}
    with database.connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM devices WHERE device_id = ?",
            ("race-dev-1",),
        ).fetchone()["c"]
    assert n == 1


def test_auth_device_double_post_idempotent():
    body = {"device_id": "race-dev-2"}
    r1 = client.post("/api/v1/auth/device", json=body)
    r2 = client.post("/api/v1/auth/device", json=body)
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    assert r1.json()["device_id"] == r2.json()["device_id"] == "race-dev-2"
