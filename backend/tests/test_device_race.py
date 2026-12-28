"""POST /auth/device idempotency under concurrent first registration.

Production 2026-12-28: two near-simultaneous /auth/device calls for
the same new device_id both passed the existence check, then the
loser's INSERT hit the devices.device_id UNIQUE constraint -> 500.
Registration must be idempotent: every concurrent caller succeeds
and sees the same single row.

Round 2 (ChatGPT P2): targeted ON CONFLICT(device_id) DO NOTHING
instead of INSERT OR IGNORE, so non-device_id constraint errors
still raise; barrier-synchronised concurrency; first-writer-wins
birth_date semantics pinned by test.
"""
import os
import sqlite3
import tempfile
import threading

import pytest

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-device-race-test-")
os.environ["JWT_SECRET"] = "test-secret"
for k in ("DASHSCOPE_API_KEY", "HUNYUAN_API_KEY", "SILICONFLOW_API_KEY",
          "ZHIPU_API_KEY", "GENERIC_LLM_API_KEY"):
    os.environ.pop(k, None)

from fastapi.testclient import TestClient  # noqa: E402

from app import database  # noqa: E402
from app.crypto import decrypt_text  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()


def _run_concurrently(workers):
    """Start all workers behind one barrier so they hit the
    check-then-insert window together, not sequentially."""
    barrier = threading.Barrier(len(workers))
    results, errors = [], []

    def run(fn):
        try:
            barrier.wait(timeout=10)
            results.append(fn())
        except Exception as e:  # noqa: BLE001 - collected for assert
            errors.append(e)

    threads = [threading.Thread(target=run, args=(fn,)) for fn in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads)
    return results, errors


def _device_count(device_id):
    with database.connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS c FROM devices WHERE device_id = ?",
            (device_id,),
        ).fetchone()["c"]


def test_concurrent_get_or_create_same_device():
    results, errors = _run_concurrently([
        lambda: database.get_or_create_device(
            "race-dev-1", birth_date="1990-01-01")
        for _ in range(8)
    ])

    assert errors == []
    assert len(results) == 8
    assert {r["device_id"] for r in results} == {"race-dev-1"}
    assert _device_count("race-dev-1") == 1


def test_auth_device_concurrent_post_idempotent():
    def post():
        # One TestClient per thread: the client itself is not
        # documented thread-safe, the app/DB path under test is.
        return TestClient(app).post(
            "/api/v1/auth/device", json={"device_id": "race-dev-2"})

    results, errors = _run_concurrently([post for _ in range(8)])

    assert errors == []
    assert [r.status_code for r in results] == [200] * 8, \
        [r.text for r in results]
    assert {r.json()["device_id"] for r in results} == {"race-dev-2"}
    assert _device_count("race-dev-2") == 1


def test_concurrent_different_birth_dates_first_writer_wins():
    """Two adult birth_dates race for one new device: exactly one
    row is stored and BOTH callers see the winner's age/birth_date
    (never their own losing value, never a mix)."""
    birth_dates = ["1990-01-01", "1980-06-15"]
    results, errors = _run_concurrently([
        (lambda bd=bd: database.get_or_create_device(
            "race-dev-bd", birth_date=bd))
        for bd in birth_dates
    ])

    assert errors == []
    assert _device_count("race-dev-bd") == 1
    with database.connect() as conn:
        row = conn.execute(
            "SELECT age, birth_date FROM devices WHERE device_id = ?",
            ("race-dev-bd",),
        ).fetchone()
    stored_birth_date = decrypt_text(row["birth_date"])
    assert stored_birth_date in birth_dates
    expected_age = database.age_from_birth_date(
        database.parse_birth_date(stored_birth_date))
    assert row["age"] == expected_age
    # Both callers returned the winner's row.
    assert {r["age"] for r in results} == {expected_age}
    assert all(r["has_birth_date"] and r["is_adult"] for r in results)


def test_non_device_id_constraint_error_not_swallowed():
    """ON CONFLICT(device_id) must only ignore the device_id race.
    A different UNIQUE violation (simulating a future constraint via
    a partial unique index on age) must raise, not silently return
    None/a fake success the way INSERT OR IGNORE would."""
    with database.connect() as conn:
        conn.execute(
            "CREATE UNIQUE INDEX idx_test_constraint_age"
            " ON devices(age) WHERE device_id LIKE 'constraint-%'")
    try:
        database.get_or_create_device(
            "constraint-a", birth_date="1990-01-01")
        with pytest.raises(sqlite3.IntegrityError):
            database.get_or_create_device(
                "constraint-b", birth_date="1990-01-01")
        assert _device_count("constraint-b") == 0
        # The device_id race itself is still idempotent under the
        # extra constraint: re-registering constraint-a returns it.
        again = database.get_or_create_device(
            "constraint-a", birth_date="1990-01-01")
        assert again["device_id"] == "constraint-a"
    finally:
        with database.connect() as conn:
            conn.execute("DROP INDEX IF EXISTS idx_test_constraint_age")
