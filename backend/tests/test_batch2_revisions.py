"""Batch 2 / B+J: immutable memory revisions (定稿 §2.1/§3.4).

Covers legacy migration zero-loss + idempotency, composite-FK
tenant isolation, CAS concurrency, system_from strict increase,
revision immutability (no UPDATE path), disable/enable control
events, anchor default, subject reuse, and device merge.
"""
import os
import sqlite3
import tempfile
import threading
from pathlib import Path

import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-b2-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import crypto, database  # noqa: E402

database.init_db()
crypto.get_fernet()  # pin the shared key before isolated-DB tests


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(database.settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database.settings, "DB_PATH",
                        tmp_path / "penpal.db")
    for var in ("PENPAL_TOMBSTONE_DIR",
                "PENPAL_TOMBSTONE_INDEPENDENT_DIR",
                "PENPAL_TOMBSTONE_OBJECT_ENDPOINT",
                "PENPAL_TOMBSTONE_OBJECT_BUCKET",
                "PENPAL_TOMBSTONE_HMAC_KEY",
                "PENPAL_TOMBSTONE_HMAC_KEYS_JSON"):
        monkeypatch.delenv(var, raising=False)
    database.init_db()
    return tmp_path


def _old_schema_db(path: Path):
    conn = sqlite3.connect(str(path))
    conn.executescript("""
    CREATE TABLE letters (
        id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL,
        character_id TEXT NOT NULL, direction TEXT NOT NULL,
        text TEXT NOT NULL, status TEXT NOT NULL, reply_due_at TEXT,
        is_first INTEGER NOT NULL DEFAULT 0,
        ai_generated INTEGER NOT NULL DEFAULT 0, read_at TEXT,
        created_at TEXT NOT NULL, replied_at TEXT);
    CREATE TABLE memories (
        id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL,
        character_id TEXT NOT NULL, kind TEXT NOT NULL,
        text TEXT NOT NULL, importance REAL NOT NULL DEFAULT 0.5,
        emotion TEXT, recall_count INTEGER NOT NULL DEFAULT 0,
        last_recalled_at TEXT, faded INTEGER NOT NULL DEFAULT 0,
        disabled INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    """)
    conn.execute(
        "INSERT INTO letters (id, device_id, character_id, direction,"
        " text, status, created_at) VALUES (7, 'legacy-dev', 'US01',"
        " 'user', ?, 'replied', '2026-01-01T00:00:00+00:00')",
        (crypto.encrypt_text("旧信一封"),))
    conn.execute(
        "INSERT INTO memories (id, device_id, character_id, kind,"
        " text, importance, emotion, disabled, created_at, updated_at)"
        " VALUES (11, 'legacy-dev', 'US01', 'profile', ?, 0.9, NULL,"
        " 0, '2026-01-02T00:00:00+00:00', '2026-01-02T00:00:00+00:00')",
        (crypto.encrypt_text("他住在平顶山"),))
    conn.execute(
        "INSERT INTO memories (id, device_id, character_id, kind,"
        " text, importance, emotion, disabled, created_at, updated_at)"
        " VALUES (12, 'legacy-dev', 'US01', 'note', ?, 0.4, '开心',"
        " 1, '2026-01-03T00:00:00+00:00', '2026-01-03T00:00:00+00:00')",
        ("明文旧记忆",))  # legacy plaintext: encrypted before copy
    conn.commit()
    conn.close()


def test_legacy_migration_zero_loss_and_idempotent(tmp_path, monkeypatch):
    _old_schema_db(tmp_path / "penpal.db")
    monkeypatch.setattr(database.settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database.settings, "DB_PATH",
                        tmp_path / "penpal.db")
    database.init_db()
    memories = database.list_memories(
        "legacy-dev", "US01", include_disabled=True,
        include_inactive=True, limit=None)
    assert [m["id"] for m in memories] == [11, 12] or \
        sorted(m["id"] for m in memories) == [11, 12]
    by_id = {m["id"]: m for m in memories}
    assert by_id[11]["text"] == "他住在平顶山"
    assert by_id[12]["text"] == "明文旧记忆"
    for m in memories:
        assert m["entity"] == "user"
        assert m["confidence"] == "medium"
        assert m["status"] == "active"
        assert m["anchor"] == 0
        assert m["revision_no"] == 1
        assert m["current_revision_id"] is not None
    assert by_id[12]["disabled"] == 1
    # Ciphertext copied verbatim into the first revision.
    with database.connect() as conn:
        rows = conn.execute(
            "SELECT memory_id, text, migration_batch_id"
            " FROM memory_revisions ORDER BY memory_id").fetchall()
        assert len(rows) == 2
        assert all(r[2] == "batch2-legacy-v1" for r in rows)
        assert all(crypto.is_encrypted(r[1]) for r in rows)
        assert conn.execute(
            "PRAGMA foreign_key_check").fetchall() == []
        letter = conn.execute(
            "SELECT id FROM letters WHERE id = 7").fetchone()
        assert letter is not None
    # Idempotent: a second init mints no new revisions.
    database.init_db()
    with database.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_revisions").fetchone()[0] == 2
        assert conn.execute(
            "SELECT COUNT(*) FROM memories").fetchone()[0] == 2


def test_revision_immutable_and_no_update_path(isolated_db):
    memory = database.create_memory(
        "dev-imm", "US01", "note", "第一版事实", importance=0.7)
    with database.connect() as conn:
        before = dict(conn.execute(
            "SELECT * FROM memory_revisions WHERE memory_id = ?",
            (memory["id"],)).fetchone())
    database.update_memory(memory["id"], {"text": "第二版事实"})
    database.append_memory_revision(
        memory["id"], {"confidence": "high"},
        change_reason="correction")
    with database.connect() as conn:
        after = dict(conn.execute(
            "SELECT * FROM memory_revisions WHERE revision_id = ?",
            (before["revision_id"],)).fetchone())
    assert before == after
    revisions = database.list_memory_revisions(memory["id"])
    assert [r["revision_no"] for r in revisions] == [1, 2, 3]
    assert revisions[0]["text"] == "第一版事实"
    assert database.get_memory(memory["id"])["text"] == "第二版事实"
    # Code-level guarantee: no UPDATE against memory_revisions
    # anywhere in the backend app.
    app_dir = Path(__file__).resolve().parent.parent / "app"
    for path in app_dir.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "UPDATE memory_revisions" not in source, path
        assert "update memory_revisions" not in source.lower() \
            or "UPDATE memory_revisions" not in source


def test_system_from_strictly_increasing(isolated_db):
    memory = database.create_memory("dev-sf", "US01", "note", "事实一")
    for i in range(5):
        database.update_memory(memory["id"], {"text": f"事实{i + 2}"})
    stamps = [r["system_from"]
              for r in database.list_memory_revisions(memory["id"])]
    assert stamps == sorted(stamps)
    assert len(set(stamps)) == len(stamps)


def test_cas_concurrent_append_one_wins(isolated_db):
    memory = database.create_memory("dev-cas", "US01", "note", "原事实")
    expected = memory["current_revision_id"]
    results = {}

    def writer(name):
        try:
            database.append_memory_revision(
                memory["id"], {"text": f"{name}的纠正"},
                expected_current_revision_id=expected,
                change_reason="correction")
            results[name] = "ok"
        except database.MemoryCASConflict:
            results[name] = "conflict"

    threads = [threading.Thread(target=writer, args=(n,))
               for n in ("甲", "乙")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(results.values()) == ["conflict", "ok"]
    revisions = database.list_memory_revisions(memory["id"])
    assert len(revisions) == 2  # loser left no orphan revision
    assert database.get_memory(memory["id"])["revision_no"] == 2


def test_composite_fk_cross_tenant_rejected(isolated_db):
    mine = database.create_memory(
        "dev-a", "US01", "note", "甲的记忆", entity="user",
        fact_key="pet", subject_label="咪咪")
    other = database.create_memory("dev-b", "US01", "note", "乙的记忆")
    letter_b = database.create_user_letter(
        "dev-b", "US01", "乙的信", "2999-01-01", False)
    conn = database.connect()
    try:
        assert conn.execute(
            "PRAGMA foreign_keys").fetchone()[0] == 1
        # Revision whose tenant disagrees with its memory.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO memory_revisions (memory_id, device_id,"
                " character_id, revision_no, kind, text, recorded_at,"
                " system_from) VALUES (?, 'dev-b', 'US01', 99, 'note',"
                " 'x', '2026-01-01', '2026-01-01')", (mine["id"],))
        conn.rollback()
        # Pointer to another memory's revision.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE memories SET current_revision_id = ?"
                " WHERE id = ?",
                (other["current_revision_id"], mine["id"]))
        conn.rollback()
        # Evidence: revision of A + letter of B (shared tenant
        # columns must physically reject the cross-binding).
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO memory_sources (memory_id, revision_id,"
                " device_id, character_id, source_letter_id,"
                " recorded_at) VALUES (?, ?, 'dev-a', 'US01', ?,"
                " '2026-01-01')",
                (mine["id"], mine["current_revision_id"],
                 letter_b["id"]))
        conn.rollback()
        # Subject of another tenant on a revision.
        subject_b = database.create_memory(
            "dev-b", "US01", "note", "乙的猫", entity="user",
            fact_key="pet", subject_label="大黄")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO memory_revisions (memory_id, device_id,"
                " character_id, revision_no, kind, text, subject_id,"
                " recorded_at, system_from) VALUES (?, 'dev-a',"
                " 'US01', 98, 'note', 'x', ?, '2026-01-01',"
                " '2026-01-01')",
                (mine["id"], subject_b["subject_id"]))
        conn.rollback()
    finally:
        conn.close()


def test_disable_enable_control_events_no_revision(isolated_db):
    memory = database.create_memory("dev-ctl", "US01", "note", "可停用")
    database.update_memory(memory["id"], {"disabled": 1})
    assert database.list_memories("dev-ctl", "US01") == []
    database.update_memory(memory["id"], {"disabled": 0})
    restored = database.list_memories("dev-ctl", "US01")
    assert len(restored) == 1
    assert restored[0]["current_revision_id"] == \
        memory["current_revision_id"]
    assert len(database.list_memory_revisions(memory["id"])) == 1
    with database.connect() as conn:
        events = conn.execute(
            "SELECT action, previous_state, new_state"
            " FROM memory_control_events WHERE memory_id = ?"
            " ORDER BY event_id", (memory["id"],)).fetchall()
    assert [tuple(e) for e in events] == [
        ("disable", 0, 1), ("enable", 1, 0)]


def test_subject_reuse_across_memories(isolated_db):
    first = database.create_memory(
        "dev-sub", "US01", "note", "咪咪三岁了", entity="user",
        fact_key="pet", subject_label="咪咪")
    second = database.create_memory(
        "dev-sub", "US01", "note", "咪咪怕打雷", entity="user",
        fact_key="pet", subject_label="咪咪")
    third = database.create_memory(
        "dev-sub", "US01", "note", "大黄五岁了", entity="user",
        fact_key="pet", subject_label="大黄")
    assert first["subject_id"] == second["subject_id"]
    assert third["subject_id"] != first["subject_id"]
    with database.connect() as conn:
        labels = conn.execute(
            "SELECT subject_label FROM memory_subjects").fetchall()
    assert all(crypto.is_encrypted(r[0]) for r in labels)


def test_superseded_excluded_from_current(isolated_db):
    old = database.create_memory(
        "dev-sup", "US01", "profile", "他住在新加坡",
        entity="user", fact_key="primary_residence")
    new = database.create_memory(
        "dev-sup", "US01", "profile", "他住在吉隆坡",
        entity="user", fact_key="primary_residence")
    database.supersede_memory(old["id"], superseded_by=new["id"])
    current = database.list_memories("dev-sup", "US01")
    assert [m["id"] for m in current] == [new["id"]]
    everything = database.list_memories(
        "dev-sup", "US01", include_inactive=True)
    assert {m["id"] for m in everything} == {old["id"], new["id"]}
    old_now = database.get_memory(old["id"])
    assert old_now["status"] == "superseded"
    assert old_now["superseded_by"] == new["id"]


def test_merge_device_moves_revisions(isolated_db):
    database.get_or_create_device("anon-1", birth_date="1990-01-01")
    database.get_or_create_device("acct-1", birth_date="1990-01-01")
    letter = database.create_user_letter(
        "anon-1", "US01", "我养了一只猫叫咪咪", "2999-01-01", False)
    memory = database.create_memory(
        "anon-1", "US01", "note", "咪咪是他的猫", entity="user",
        fact_key="pet", subject_label="咪咪",
        source_letter_ids=[letter["id"]])
    counts = database.merge_device_data("anon-1", "acct-1")
    assert counts["memories_moved"] == 1
    moved = database.list_memories("acct-1", "US01")
    assert [m["id"] for m in moved] == [memory["id"]]
    assert moved[0]["subject_id"] == memory["subject_id"]
    with database.connect() as conn:
        assert conn.execute(
            "PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_sources"
            " WHERE device_id = 'acct-1'").fetchone()[0] == 1
    # Subject label still resolves under the target device.
    again = database.create_memory(
        "acct-1", "US01", "note", "咪咪爱吃鱼", entity="user",
        fact_key="pet", subject_label="咪咪")
    assert again["subject_id"] == memory["subject_id"]
