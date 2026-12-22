"""Batch 2: deletion tombstones + independent fault domain
(定稿 §2.5) and source-letter deletion re-evaluation (§2.1b).

Crash injection at every protocol stage, waste-number abort fill,
EOF-partial truncation rule (seq > independent_checkpoint),
hard-block branches, manifest commit semantics, object-store
abstraction, and evidence re-evaluation transactions.
"""
import json
import os
import tempfile
from pathlib import Path

import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-b2t-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import crypto, database, tombstones  # noqa: E402

database.init_db()
crypto.get_fernet()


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


def _independent(tmp_path: Path) -> Path:
    return tmp_path / "tombstone-independent"


def test_delete_commits_manifest_then_erases(isolated_db):
    memory = database.create_memory("dev-del", "US01", "note", "要删的")
    assert database.delete_memory_for_device("dev-del", memory["id"])
    assert database.get_memory(memory["id"]) is None
    status = tombstones.status()
    assert status["checkpoint"] == 1
    assert status["local_mirror"] == 1
    assert status["local_mirror"] <= status["checkpoint"]
    manifest = json.loads(
        (_independent(isolated_db) / "commit-manifest.json")
        .read_text())
    assert manifest["checkpoint"] == 1
    assert manifest["tombstone_sequences"] == [1]
    # Replay is idempotent and does not resurrect.
    database.init_db()
    assert database.get_memory(memory["id"]) is None


def test_crash_after_intent_recovery_continues(isolated_db):
    memory = database.create_memory("dev-crash1", "US01", "note", "意图")
    def crash(stage):
        if stage == "after_local_intent":
            raise tombstones.SimulatedCrash(stage)
    with pytest.raises(tombstones.SimulatedCrash):
        tombstones.delete_target(
            target_type="memory", target_id=memory["id"],
            device_id="dev-crash1", character_id="US01",
            erase=database._erase_tombstone_target,
            isolate=database._isolate_tombstone_target,
            fault_hook=crash)
    # Uncommitted: still present, checkpoint has not covered it.
    assert database.get_memory(memory["id"]) is not None
    assert tombstones.status()["checkpoint"] == 0
    # Recovery continues the intent to a commit and erases.
    database.init_db()
    assert database.get_memory(memory["id"]) is None
    assert tombstones.status()["checkpoint"] == 1


def test_crash_after_manifest_recovery_erases(isolated_db):
    memory = database.create_memory("dev-crash2", "US01", "note", "已承诺")
    def crash(stage):
        if stage == "after_manifest":
            raise tombstones.SimulatedCrash(stage)
    with pytest.raises(tombstones.SimulatedCrash):
        tombstones.delete_target(
            target_type="memory", target_id=memory["id"],
            device_id="dev-crash2", character_id="US01",
            erase=database._erase_tombstone_target,
            fault_hook=crash)
    # Committed in the independent domain, not yet erased locally.
    assert tombstones.status()["checkpoint"] == 1
    assert database.get_memory(memory["id"]) is not None
    database.init_db()
    assert database.get_memory(memory["id"]) is None


def test_crash_after_highwater_waste_abort_filled(isolated_db):
    memory = database.create_memory("dev-waste", "US01", "note", "废号")
    def crash(stage):
        if stage == "after_highwater":
            raise tombstones.SimulatedCrash(stage)
    with pytest.raises(tombstones.SimulatedCrash):
        tombstones.delete_target(
            target_type="memory", target_id=memory["id"],
            device_id="dev-waste", character_id="US01",
            erase=database._erase_tombstone_target,
            fault_hook=crash)
    # Sequence 1 was reserved (dual-confirmed) but never used.
    assert database.get_memory(memory["id"]) is not None
    database.init_db()  # abort-fills sequence 1, checkpoint passes it
    status = tombstones.status()
    assert status["checkpoint"] == 1
    records = [json.loads(line) for line in
               (isolated_db / "memory_tombstones.jsonl")
               .read_text().splitlines() if line.strip()]
    assert [(r["sequence_no"], r["kind"]) for r in records] == \
        [(1, "abort")]
    # The memory itself was never deleted; a fresh delete takes
    # sequence 2 (numbers are never reused).
    assert database.get_memory(memory["id"]) is not None
    assert database.delete_memory_for_device("dev-waste", memory["id"])
    assert tombstones.status()["checkpoint"] == 2


def test_eof_partial_truncated_when_seq_above_checkpoint(isolated_db):
    memory = database.create_memory("dev-eof", "US01", "note", "先删")
    database.delete_memory_for_device("dev-eof", memory["id"])
    assert tombstones.status()["checkpoint"] == 1
    # Simulate a torn append of sequence 2 (never committed).
    with open(isolated_db / "memory_tombstones.jsonl", "ab") as fh:
        fh.write(b'{"sequence_no": 2, "deletion_id": "torn", "hmac": "ab')
    database.init_db()  # truncates the partial, serves normally
    content = (isolated_db / "memory_tombstones.jsonl").read_bytes()
    assert b"torn" not in content
    assert tombstones.status()["checkpoint"] == 1


def test_eof_partial_at_or_below_checkpoint_hard_block(isolated_db):
    memory = database.create_memory("dev-eof2", "US01", "note", "已删")
    database.delete_memory_for_device("dev-eof2", memory["id"])
    # Corrupt the committed record into a partial tail: sequence 1
    # is <= checkpoint, truncation would erase a committed
    # deletion — hard block instead.
    path = isolated_db / "memory_tombstones.jsonl"
    path.write_bytes(b'{"sequence_no": 1, "deletion_id": "x"')
    # Independent copy still holds the record, so recovery can
    # prove the commitment; remove it too to simulate loss.
    (_independent(isolated_db)
     / "memory_tombstones.jsonl").write_bytes(
        b'{"sequence_no": 1, "deletion_id": "x"')
    with pytest.raises(tombstones.TombstoneHardBlock):
        database.init_db()


def test_hmac_failure_hard_block(isolated_db):
    memory = database.create_memory("dev-hmac", "US01", "note", "签名")
    database.delete_memory_for_device("dev-hmac", memory["id"])
    path = _independent(isolated_db) / "memory_tombstones.jsonl"
    record = json.loads(path.read_text().splitlines()[0])
    record["device_id"] = "someone-else"  # tamper, HMAC now wrong
    path.write_text(json.dumps(record) + "\n")
    with pytest.raises(tombstones.TombstoneHardBlock):
        database.init_db()


def test_committed_tombstone_missing_hard_block(isolated_db):
    memory = database.create_memory("dev-missing", "US01", "note", "缺失")
    database.delete_memory_for_device("dev-missing", memory["id"])
    (isolated_db / "memory_tombstones.jsonl").unlink()
    (_independent(isolated_db)
     / "memory_tombstones.jsonl").unlink()
    with pytest.raises(tombstones.TombstoneHardBlock):
        database.init_db()


def test_local_mirror_ahead_of_independent_hard_block(isolated_db):
    memory = database.create_memory("dev-mirror", "US01", "note", "镜像")
    database.delete_memory_for_device("dev-mirror", memory["id"])
    (isolated_db / "memory_tombstone_checkpoint.json").write_text(
        json.dumps({"checkpoint": 99}))
    with pytest.raises(tombstones.TombstoneHardBlock):
        database.init_db()


def test_independent_unreachable_pending_isolated(
        isolated_db, monkeypatch):
    memory = database.create_memory("dev-pending", "US01", "note", "待删")
    monkeypatch.setenv(
        "PENPAL_TOMBSTONE_OBJECT_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("PENPAL_TOMBSTONE_OBJECT_BUCKET", "tombstones")
    monkeypatch.setenv("PENPAL_TOMBSTONE_OBJECT_ACCESS_KEY", "ak")
    monkeypatch.setenv("PENPAL_TOMBSTONE_OBJECT_SECRET_KEY", "sk")
    with pytest.raises(tombstones.DeletionNotCommitted):
        database.delete_memory_for_device("dev-pending", memory["id"])
    # Not deleted, but isolated: disabled, never injected.
    current = database.get_memory(memory["id"])
    assert current is not None and current["disabled"] == 1
    assert database.list_memories("dev-pending", "US01") == []
    monkeypatch.delenv("PENPAL_TOMBSTONE_OBJECT_ENDPOINT")
    monkeypatch.delenv("PENPAL_TOMBSTONE_OBJECT_BUCKET")
    # The independent domain was unreachable before an intent
    # could be persisted, so recovery has nothing to continue:
    # the client got 503 and retries; the retry commits + erases.
    # (An intent that DID persist auto-completes on recovery —
    # see test_crash_after_intent_recovery_continues.)
    database.init_db()
    assert database.get_memory(memory["id"]) is not None
    assert database.delete_memory_for_device(
        "dev-pending", memory["id"])
    assert database.get_memory(memory["id"]) is None


def test_object_store_manifest_commit_semantics(isolated_db):
    """Object-storage abstraction against an in-memory fake S3:
    tombstone object + high-water persist BEFORE the manifest PUT,
    which is the single atomic commit point."""
    store = tombstones.ObjectIndependentStore({
        "endpoint": "https://objects.example.test",
        "bucket": "bkt", "prefix": "pfx", "access_key": "ak",
        "secret_key": "sk", "region": "us-east-1"})
    objects = {}
    order = []

    def fake_request(method, key, body=None, query=""):
        order.append((method, key))
        if method == "PUT":
            objects[key] = body
            return 200, b""
        if query:  # LIST
            keys = sorted(k for k in objects
                          if k.startswith("pfx/tombstones/"))
            xml = ("<ListBucketResult>" + "".join(
                f"<Contents><Key>{k}</Key></Contents>" for k in keys)
                + "</ListBucketResult>")
            return 200, xml.encode()
        if key in objects:
            return 200, objects[key]
        return 404, b""

    store._request = fake_request
    erased = []
    memory = database.create_memory("dev-obj", "US01", "note", "对象存储")
    original_store = tombstones.independent_store
    tombstones.independent_store = lambda: store
    try:
        record = tombstones.delete_target(
            target_type="memory", target_id=memory["id"],
            device_id="dev-obj", character_id="US01",
            erase=lambda r: (erased.append(r),
                             database._erase_tombstone_target(r))[1])
    finally:
        tombstones.independent_store = original_store
    assert record["sequence_no"] == 1
    assert database.get_memory(memory["id"]) is None
    put_keys = [key for method, key in order if method == "PUT"]
    manifest_at = put_keys.index("pfx/commit-manifest.json")
    assert put_keys.index("pfx/highwater.json") < manifest_at
    assert any(k.startswith("pfx/tombstones/")
               for k in put_keys[:manifest_at])
    manifest = json.loads(objects["pfx/commit-manifest.json"])
    assert manifest["checkpoint"] == 1


# ---- source-letter deletion: evidence re-evaluation ----

def _memory_with_evidence(device, letters, confidence="high"):
    return database.create_memory(
        device, "US01", "profile", "他住在新加坡", importance=0.9,
        entity="user", fact_key="primary_residence",
        confidence=confidence,
        source_letter_ids=[lt["id"] for lt in letters])


def test_delete_letter_reevaluates_high_to_medium(isolated_db):
    device = "dev-reeval1"
    l1 = database.create_user_letter(
        device, "US01", "我住在新加坡。", "2999-01-01", False)
    l2 = database.create_user_letter(
        device, "US01", "新加坡这边下雨了。", "2999-01-01", False)
    memory = _memory_with_evidence(device, [l1, l2])
    assert database.delete_letter_for_device(device, l1["id"])
    current = database.get_memory(memory["id"])
    assert current["confidence"] == "medium"
    assert current["status"] == "active"
    revisions = database.list_memory_revisions(memory["id"])
    assert len(revisions) == 2
    assert revisions[1]["change_reason"] == "evidence_removed"
    assert revisions[0]["confidence"] == "high"  # history untouched
    with database.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM letters WHERE id = ?",
            (l1["id"],)).fetchone()[0] == 0
        remaining = conn.execute(
            "SELECT source_letter_id FROM memory_sources"
            " WHERE revision_id = ?",
            (current["current_revision_id"],)).fetchall()
    assert [r[0] for r in remaining] == [l2["id"]]


def test_delete_sole_evidence_letter_disputed_low(isolated_db):
    device = "dev-reeval2"
    letter = database.create_user_letter(
        device, "US01", "我住在新加坡。", "2999-01-01", False)
    memory = _memory_with_evidence(device, [letter])
    assert database.delete_letter_for_device(device, letter["id"])
    current = database.get_memory(memory["id"])
    assert current["confidence"] == "low"
    assert current["status"] == "disputed"


def test_delete_letter_remaining_evidence_unchanged(isolated_db):
    device = "dev-reeval3"
    letters = [database.create_user_letter(
        device, "US01", f"第{i}封提到新加坡。", "2999-01-01", False)
        for i in range(3)]
    memory = _memory_with_evidence(device, letters)
    assert database.delete_letter_for_device(device, letters[0]["id"])
    current = database.get_memory(memory["id"])
    assert current["confidence"] == "high"
    assert len(database.list_memory_revisions(memory["id"])) == 1


def test_delete_letter_correction_evidence_keeps_high(isolated_db):
    device = "dev-reeval4"
    l1 = database.create_user_letter(
        device, "US01", "我住在新加坡。", "2999-01-01", False)
    l2 = database.create_user_letter(
        device, "US01", "纠正：我住在新加坡没错。", "2999-01-01", False)
    memory = database.create_memory(
        device, "US01", "profile", "他住在新加坡", confidence="high",
        source_letter_ids=[l1["id"]])
    database.apply_correction_proposals(
        device, "US01",
        [{"target_memory_id": memory["id"], "text": "他住在新加坡",
          "correction_type": "correction"}],
        trigger_letter_ids=[l2["id"]])
    assert database.delete_letter_for_device(device, l1["id"])
    current = database.get_memory(memory["id"])
    assert current["confidence"] == "high"
    assert current["status"] == "active"


def test_delete_foreign_letter_refused(isolated_db):
    letter = database.create_user_letter(
        "dev-owner", "US01", "我的信", "2999-01-01", False)
    assert database.delete_letter_for_device(
        "dev-intruder", letter["id"]) is False
    assert database.get_letter("dev-owner", letter["id"]) is not None
