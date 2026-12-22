"""Batch 2 dual-review fixes (first reviewer 3 P0 / 3 P1 +
second reviewer supplements): deletion-pending isolation of
letters and derived objects, correction atomic publish gate,
inactive-fact resurrection, object-store pagination/SigV4,
independent-domain loss repair, user_edit evidence inheritance,
segment memory refresh, prompt-stage correction CAS, input
revision TOCTOU, supersede crash recovery, usage/correction
composite FKs + migration, multi-value subject validation,
memory_settings merge fail-closed."""
import json
import os
import sqlite3
import tempfile
from unittest.mock import patch

import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-b2r-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import (crypto, database, eligibility, evolution,  # noqa: E402
                 tombstones)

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


def _payload(memories, summary="我是他的笔友。", corrections=None):
    data = {"memories": memories, "persona_summary": summary}
    if corrections is not None:
        data["corrections"] = corrections
    return json.dumps(data, ensure_ascii=False)


def _unreachable_object_store(monkeypatch):
    monkeypatch.setenv(
        "PENPAL_TOMBSTONE_OBJECT_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("PENPAL_TOMBSTONE_OBJECT_BUCKET", "tombstones")
    monkeypatch.setenv("PENPAL_TOMBSTONE_OBJECT_ACCESS_KEY", "ak")
    monkeypatch.setenv("PENPAL_TOMBSTONE_OBJECT_SECRET_KEY", "sk")


# ---- P0-1 + derived isolation: deletion pending ----

def test_letter_deletion_pending_isolates_letter_and_derived(
        isolated_db, monkeypatch):
    device = "rev-letter-pending"
    letter = database.create_user_letter(
        device, "US01", "我住在新加坡，养了一只猫。", "2999-01-01", False)
    memory = database.create_memory(
        device, "US01", "profile", "他住在新加坡",
        source_letter_ids=[letter["id"]])
    eligibility.evaluate_letter(
        {"id": letter["id"], "direction": "user",
         "text": "我住在新加坡，养了一只猫。"})
    eligibility.evaluate_text(memory["id"], "memory", memory["text"])
    eligibility.add_lineage_edge(
        memory["id"], "memory", letter["id"], "letter")
    summary_id = eligibility.persona_summary_id(device, "US01")
    eligibility.evaluate_text(summary_id, "persona_summary", "摘要")
    eligibility.add_lineage_edge(
        summary_id, "persona_summary", letter["id"], "letter")
    assert eligibility.is_eligible(letter["id"], "letter")
    assert eligibility.is_eligible(memory["id"], "memory")
    assert eligibility.is_eligible(summary_id, "persona_summary")

    _unreachable_object_store(monkeypatch)
    with pytest.raises(tombstones.DeletionNotCommitted):
        database.delete_letter_for_device(device, letter["id"])
    # Immediately blocked everywhere, not only after commit.
    record = eligibility.get_eligibility(letter["id"], "letter")
    assert record["eligibility"] == "pending"
    assert record["reason_code"] == "deletion_pending"
    assert not eligibility.is_eligible(letter["id"], "letter")
    assert not eligibility.is_eligible(memory["id"], "memory")
    assert not eligibility.is_eligible(summary_id, "persona_summary")
    assert eligibility.filter_eligible_letters(
        database.list_thread(device, "US01")) == []
    assert eligibility.filter_eligible_memories(
        database.list_memories(device, "US01")) == []

    monkeypatch.delenv("PENPAL_TOMBSTONE_OBJECT_ENDPOINT")
    monkeypatch.delenv("PENPAL_TOMBSTONE_OBJECT_BUCKET")
    assert database.delete_letter_for_device(device, letter["id"])
    # Derived memory re-evaluated (sole evidence -> low/disputed)
    # and restored from deletion_pending; summary stays pending.
    current = database.get_memory(memory["id"])
    assert current["status"] == "disputed"
    assert eligibility.is_eligible(memory["id"], "memory")
    summary_record = eligibility.get_eligibility(
        summary_id, "persona_summary")
    assert summary_record["eligibility"] == "pending"
    assert summary_record["reason_code"] == "source_deleted"


def test_memory_deletion_pending_isolates_derived_summary(
        isolated_db, monkeypatch):
    device = "rev-memory-pending"
    memory = database.create_memory(device, "US01", "note", "他喜欢薄荷")
    eligibility.evaluate_text(memory["id"], "memory", memory["text"])
    summary_id = eligibility.persona_summary_id(device, "US01")
    eligibility.evaluate_text(summary_id, "persona_summary", "摘要")
    eligibility.add_lineage_edge(
        summary_id, "persona_summary", memory["id"], "memory")
    _unreachable_object_store(monkeypatch)
    with pytest.raises(tombstones.DeletionNotCommitted):
        database.delete_memory_for_device(device, memory["id"])
    assert database.get_memory(memory["id"])["disabled"] == 1
    assert not eligibility.is_eligible(memory["id"], "memory")
    assert not eligibility.is_eligible(summary_id, "persona_summary")
    record = eligibility.get_eligibility(summary_id, "persona_summary")
    assert record["eligibility"] == "pending"
    assert record["reason_code"] == "deletion_pending"


# ---- P0-2: correction atomic publish gate ----

def test_correction_source_snapshot_rollback_and_lineage_only_applied(
        isolated_db):
    device = "rev-correction-gate"
    mem_a = database.create_memory(device, "US01", "note", "事实甲")
    mem_b = database.create_memory(device, "US01", "note", "事实乙")
    user_letter = database.create_user_letter(
        device, "US01", "纠正甲。", "2999-01-01", False)
    ai_letter = database.create_reply_letter(
        device, "US01", "收到你的纠正。")
    for mem in (mem_a, mem_b):
        eligibility.evaluate_text(mem["id"], "memory", mem["text"])
    eligibility.evaluate_letter(
        {"id": user_letter["id"], "direction": "user",
         "text": "纠正甲。"})
    eligibility.evaluate_letter(
        {"id": ai_letter["id"], "direction": "ai",
         "text": "收到你的纠正。"})
    sources = [user_letter["id"], ai_letter["id"]]
    snapshot = eligibility.snapshot_versions(
        [(lid, "letter") for lid in sources]
        + [(mem_a["id"], "memory"), (mem_b["id"], "memory")])
    revisions = {mem_a["id"]: mem_a["current_revision_id"],
                 mem_b["id"]: mem_b["current_revision_id"]}
    proposals = [
        {"target_memory_id": mem_a["id"], "text": "纠正后的甲",
         "correction_type": "correction"},
        {"target_memory_id": mem_b["id"], "text": "纠正后的乙",
         "correction_type": "correction"}]
    # AI source letter changed after the snapshot (version bump):
    # whole batch rolls back, nothing logged, no lineage.
    eligibility.set_eligibility(
        ai_letter["id"], "letter", eligibility.PENDING,
        reason_code="deletion_pending")
    outcome = database.apply_correction_proposals(
        device, "US01", proposals,
        trigger_letter_ids=[user_letter["id"]],
        expected_revisions=dict(revisions),
        source_letter_ids=sources, snapshot=snapshot,
        expected_input_revisions=dict(revisions))
    assert outcome["publish_failed"] == 1
    assert outcome["applied"] == 0
    assert database.get_memory(mem_a["id"])["text"] == "事实甲"
    with database.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM correction_log"
            " WHERE device_id = ?", (device,)).fetchone()[0] == 0
    assert eligibility.lineage_sources(mem_a["id"], "memory") == []

    # Source eligible again + fresh snapshot: A applies (lineage
    # to BOTH letters), B CAS-conflicts (stale expected) and gets
    # NO lineage edge.
    eligibility.set_eligibility(
        ai_letter["id"], "letter", eligibility.ELIGIBLE,
        reason_code="ok")
    snapshot = eligibility.snapshot_versions(
        [(lid, "letter") for lid in sources]
        + [(mem_a["id"], "memory"), (mem_b["id"], "memory")])
    outcome = database.apply_correction_proposals(
        device, "US01", proposals,
        trigger_letter_ids=[user_letter["id"]],
        expected_revisions={mem_a["id"]: revisions[mem_a["id"]],
                            mem_b["id"]: revisions[mem_b["id"]] + 999},
        source_letter_ids=sources, snapshot=snapshot,
        expected_input_revisions=dict(revisions))
    assert outcome["applied"] == 1 and outcome["pending"] == 1
    assert outcome["publish_failed"] == 0
    assert database.get_memory(mem_a["id"])["text"] == "纠正后的甲"
    assert database.get_memory(mem_b["id"])["text"] == "事实乙"
    assert set(eligibility.lineage_sources(mem_a["id"], "memory")) == {
        (str(user_letter["id"]), "letter"),
        (str(ai_letter["id"]), "letter")}
    assert eligibility.lineage_sources(mem_b["id"], "memory") == []


def test_correction_prompt_revision_cas_not_apply_time(isolated_db):
    device = "rev-correction-prompt-cas"
    memory = database.create_memory(
        device, "US01", "profile", "他住在新加坡", importance=0.9)
    eligibility.evaluate_text(memory["id"], "memory", memory["text"])
    database.create_user_letter(
        device, "US01", "纠正：我搬到吉隆坡了。", "2999-01-01", False)
    database.update_persona(device, "US01", {
        "summary": "旧版摘要", "summary_source": "rule"})

    def fake_chat(system, user, **kw):
        # Concurrent edit lands while generation is in flight.
        database.update_memory(memory["id"], {"text": "并发改成的事实"})
        return _payload([], corrections=[{
            "target_memory_id": memory["id"], "text": "他住在吉隆坡",
            "correction_type": "correction"}])

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device, "US01", force=True)
    # The concurrent edit is never overwritten by the stale
    # correction; the job stays pending for a fresh retry.
    assert database.get_memory(memory["id"])["text"] == "并发改成的事实"
    assert out["status"] == "pending"


def test_distillation_input_revision_toctou_publish_fails(isolated_db):
    device = "rev-input-toctou"
    memory = database.create_memory(
        device, "US01", "profile", "他住在新加坡", importance=0.9)
    eligibility.evaluate_text(memory["id"], "memory", memory["text"])
    database.create_user_letter(
        device, "US01", "我开始晨跑了。", "2999-01-01", False)
    database.update_persona(device, "US01", {
        "summary": "旧版摘要", "summary_source": "rule"})

    def fake_chat(system, user, **kw):
        database.supersede_memory(memory["id"], superseded_by=None)
        return _payload([{"kind": "note", "text": "他开始晨跑",
                          "importance": 0.6}],
                        summary="新版摘要不该发布")

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "pending"
    derived = [m for m in database.list_memories(
        device, "US01", include_inactive=True)
        if m["text"] == "他开始晨跑"]
    assert derived and not eligibility.is_eligible(
        derived[0]["id"], "memory")
    assert database.get_persona(device, "US01")["summary"] == "旧版摘要"


def test_validated_fingerprint_revision_mismatch_discards():
    events = {"letters": [{"id": 1, "text": "信", "direction": "user"}]}
    memories = [{"id": 2, "kind": "note", "text": "事实",
                 "current_revision_id": 10}]
    fingerprint = evolution._input_fingerprint(
        events, memories, "", None, None)
    assert evolution._validated_reuse_ok(
        fingerprint, events, memories, "", None)
    changed = [dict(memories[0], current_revision_id=11)]
    assert not evolution._validated_reuse_ok(
        fingerprint, events, changed, "", None)


# ---- P0-3: inactive facts never resurrect ----

def test_delete_letter_inactive_memories_not_resurrected(isolated_db):
    device = "rev-inactive"
    letter = database.create_user_letter(
        device, "US01", "旧事实来源。", "2999-01-01", False)
    memories = {}
    for status in ("superseded", "historical", "resolved"):
        mem = database.create_memory(
            device, "US01", "note", f"{status} 的事实",
            source_letter_ids=[letter["id"]])
        database.append_memory_revision(
            mem["id"], {"status": status}, change_reason="test")
        memories[status] = mem["id"]
    assert database.delete_letter_for_device(device, letter["id"])
    for status, mid in memories.items():
        current = database.get_memory(mid)
        assert current["status"] == status
        assert len(database.list_memory_revisions(mid)) == 2


def test_correction_inactive_target_pending(isolated_db):
    device = "rev-correction-inactive"
    memory = database.create_memory(device, "US01", "note", "已退役")
    database.append_memory_revision(
        memory["id"], {"status": "superseded"}, change_reason="test")
    outcome = database.apply_correction_proposals(
        device, "US01",
        [{"target_memory_id": memory["id"], "text": "复活它",
          "correction_type": "correction"}])
    assert outcome["applied"] == 0 and outcome["pending"] == 1
    assert database.get_memory(memory["id"])["status"] == "superseded"


# ---- P1-1: object store ----

def test_object_store_list_pagination_and_query_encoding():
    store = tombstones.ObjectIndependentStore({
        "endpoint": "https://objects.example.test", "bucket": "bkt",
        "prefix": "pfx", "access_key": "ak", "secret_key": "sk",
        "region": "us-east-1"})
    # SigV4 canonical query: sorted, quote(safe=''), %20 not +.
    assert store._canonical_query({
        "prefix": "a b+c/d", "list-type": "2",
        "continuation-token": "x/y+z ="}) == (
        "continuation-token=x%2Fy%2Bz%20%3D&list-type=2"
        "&prefix=a%20b%2Bc%2Fd")
    queries = []
    objects = {
        "pfx/tombstones/000000000001.json": {"sequence_no": 1},
        "pfx/tombstones/000000000002.json": {"sequence_no": 2},
    }

    def fake_request(method, key, body=None, query=""):
        if query:
            queries.append(dict(query))
            if "continuation-token" not in query:
                return 200, (
                    "<ListBucketResult><IsTruncated>true"
                    "</IsTruncated><NextContinuationToken>tok/2+"
                    "</NextContinuationToken><Contents><Key>"
                    "pfx/tombstones/000000000001.json</Key>"
                    "</Contents></ListBucketResult>").encode()
            assert query["continuation-token"] == "tok/2+"
            return 200, (
                "<ListBucketResult><IsTruncated>false"
                "</IsTruncated><Contents><Key>"
                "pfx/tombstones/000000000002.json</Key>"
                "</Contents></ListBucketResult>").encode()
        if key in objects:
            return 200, json.dumps(objects[key]).encode()
        return 404, b""

    store._request = fake_request
    records, partial = store.read_records()
    assert [r["sequence_no"] for r in records] == [1, 2]
    assert partial is None
    assert len(queries) == 2


def test_object_store_get_json_non_dict_hard_block():
    store = tombstones.ObjectIndependentStore({
        "endpoint": "https://objects.example.test", "bucket": "bkt",
        "prefix": "pfx", "access_key": "ak", "secret_key": "sk",
        "region": "us-east-1"})
    store._request = lambda method, key, body=None, query="": (
        200, b"[1, 2, 3]")
    with pytest.raises(tombstones.TombstoneHardBlock):
        store._get_json("commit-manifest.json")


def test_independent_committed_loss_repaired_from_local(isolated_db):
    memory = database.create_memory("rev-repair", "US01", "note", "要删")
    assert database.delete_memory_for_device("rev-repair", memory["id"])
    independent_file = (isolated_db / "tombstone-independent"
                        / "memory_tombstones.jsonl")
    independent_file.unlink()  # independent copy lost, local masks it
    database.init_db()  # repairs instead of silently accepting
    assert independent_file.exists()
    records = [json.loads(line) for line in
               independent_file.read_text().splitlines() if line.strip()]
    assert [r["sequence_no"] for r in records] == [1]
    assert tombstones.status()["checkpoint"] == 1
    assert database.get_memory(memory["id"]) is None
    # Mirror image: local copy lost, independent repairs it.
    (isolated_db / "memory_tombstones.jsonl").unlink()
    database.init_db()
    assert (isolated_db / "memory_tombstones.jsonl").exists()


# ---- P1-2: user_edit inherits evidence ----

def test_user_edit_inherits_memory_sources(isolated_db):
    device = "rev-user-edit"
    letter = database.create_user_letter(
        device, "US01", "我住在新加坡。", "2999-01-01", False)
    memory = database.create_memory(
        device, "US01", "profile", "他住在新加坡", confidence="high",
        source_letter_ids=[letter["id"]])
    database.update_memory(memory["id"], {"text": "他住在新加坡东部"})
    current = database.get_memory(memory["id"])
    with database.connect() as conn:
        sources = conn.execute(
            "SELECT source_letter_id, evidence_type FROM memory_sources"
            " WHERE revision_id = ?",
            (current["current_revision_id"],)).fetchall()
    assert [tuple(r) for r in sources] == [(letter["id"], "direct")]
    # Deleting the source still re-evaluates the edited memory.
    assert database.delete_letter_for_device(device, letter["id"])
    assert database.get_memory(memory["id"])["status"] == "disputed"


# ---- P1-3: segment refresh ----

def test_segmented_distillation_refreshes_memories(isolated_db):
    device = "rev-segments"
    database.create_user_letter(
        device, "US01", "第一段日常。" * 1200 + "我开始晨跑了。",
        "2999-01-01", False)
    database.create_user_letter(
        device, "US01", "第二段日常。" * 1200 + "我养了一只猫。",
        "2999-01-01", False)
    database.update_persona(device, "US01", {
        "summary": "旧版摘要", "summary_source": "rule"})
    prompts = []

    def fake_chat(system, user, **kw):
        prompts.append(user)
        if len(prompts) == 1:
            return _payload([{"kind": "note", "text": "第一段事实标记",
                              "importance": 0.8}], summary="")
        return _payload([{"kind": "note", "text": "第二段事实标记",
                          "importance": 0.8}])

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "done", out
    assert len(prompts) == 2
    # Second segment's prompt shows the memory segment 1 published.
    assert "第一段事实标记" in prompts[1]
    texts = {m["text"] for m in database.list_memories(device, "US01")}
    assert {"第一段事实标记", "第二段事实标记"} <= texts


# ---- supersede crash recovery / atomicity ----

def test_supersede_double_active_recovery_on_restart(isolated_db):
    device = "rev-supersede-recovery"
    old = database.create_memory(
        device, "US01", "profile", "他住在新加坡",
        entity="user", fact_key="primary_residence",
        valid_from="2025-01-01")
    new = database.create_memory(
        device, "US01", "profile", "他住在吉隆坡",
        entity="user", fact_key="primary_residence",
        valid_from="2026-01-01")
    eligibility.evaluate_text(old["id"], "memory", old["text"])
    eligibility.evaluate_text(new["id"], "memory", new["text"])
    database.init_db()  # restart convergence (eligible facts only)
    assert database.get_memory(old["id"])["status"] == "superseded"
    assert database.get_memory(old["id"])["superseded_by"] == new["id"]
    assert database.get_memory(new["id"])["status"] == "active"
    revisions = len(database.list_memory_revisions(old["id"]))
    database.init_db()  # idempotent
    assert len(database.list_memory_revisions(old["id"])) == revisions


def test_supersede_successor_gone_never_revives_old(isolated_db):
    # No unconditional revive branch (dual-review round 2): a
    # missing successor cannot be told apart from a formally
    # deleted one, so the old fact stays superseded either way.
    device = "rev-supersede-orphan"
    old = database.create_memory(
        device, "US01", "profile", "他住在新加坡",
        entity="user", fact_key="primary_residence")
    new = database.create_memory(
        device, "US01", "profile", "他住在吉隆坡",
        entity="user", fact_key="primary_residence")
    eligibility.evaluate_text(old["id"], "memory", old["text"])
    eligibility.evaluate_text(new["id"], "memory", new["text"])
    database.supersede_memory(old["id"], superseded_by=new["id"])
    # Formal user deletion of the successor (tombstone protocol).
    assert database.delete_memory_for_device(device, new["id"])
    assert database.get_memory(new["id"]) is None
    database.init_db()
    assert database.get_memory(old["id"])["status"] == "superseded"


def test_recover_supersede_only_converges_eligible(isolated_db):
    # A pending (unpublished) newer fact must not displace the
    # live eligible fact at startup, nor be retired by recovery.
    device = "rev-supersede-eligible-only"
    old = database.create_memory(
        device, "US01", "profile", "他住在新加坡",
        entity="user", fact_key="primary_residence",
        valid_from="2025-01-01")
    new = database.create_memory(
        device, "US01", "profile", "他住在吉隆坡",
        entity="user", fact_key="primary_residence",
        valid_from="2026-01-01", eligibility_pending=True)
    eligibility.evaluate_text(old["id"], "memory", old["text"])
    database.init_db()
    assert database.get_memory(old["id"])["status"] == "active"
    assert database.get_memory(new["id"])["status"] == "active"
    assert not eligibility.is_eligible(new["id"], "memory")


def test_supersede_atomic_with_publish_cas_rollback(isolated_db):
    device = "rev-supersede-atomic"
    old = database.create_memory(
        device, "US01", "profile", "他住在新加坡", importance=0.9,
        entity="user", fact_key="primary_residence")
    eligibility.evaluate_text(old["id"], "memory", old["text"])
    letter = database.create_user_letter(
        device, "US01", "我搬到吉隆坡了。", "2999-01-01", False)
    eligibility.evaluate_letter(
        {"id": letter["id"], "direction": "user",
         "text": "我搬到吉隆坡了。"})
    snapshot = eligibility.snapshot_versions(
        [(letter["id"], "letter")])
    real_create = database.create_memory

    def create_then_move_old(*args, **kwargs):
        created = real_create(*args, **kwargs)
        database.update_memory(old["id"], {"text": "并发改过的旧事实"})
        return created

    with patch("app.database.create_memory",
               side_effect=create_then_move_old):
        applied = evolution._apply_llm_consolidation(
            device, "US01",
            {"memories": [{
                "kind": "profile", "text": "他住在吉隆坡",
                "emotion": None, "importance": 0.9, "entity": "user",
                "fact_key": "primary_residence",
                "confidence": "high", "update_reason": "new_period",
                "valid_from": "2026-12-01"}],
             "persona_summary": ""},
            source_letter_ids=[letter["id"]],
            source_memory_ids=[], snapshot=snapshot,
            evidence_letter_ids=[letter["id"]],
            source_memory_revisions={})
    # Publish + supersede rolled back together: new fact stays
    # unpublished, old fact stays active with the concurrent edit.
    assert applied["publish_failed"] == 1
    assert applied["superseded"] == 0
    assert database.get_memory(old["id"])["status"] == "active"
    assert database.get_memory(old["id"])["text"] == "并发改过的旧事实"
    derived = [m for m in database.list_memories(
        device, "US01", include_inactive=True)
        if m["text"] == "他住在吉隆坡"]
    assert derived and not eligibility.is_eligible(
        derived[0]["id"], "memory")


# ---- composite FKs: usage / correction_log ----

def test_usage_correction_composite_fks(isolated_db):
    mine = database.create_memory("rev-fk-a", "US01", "note", "甲的")
    other = database.create_memory("rev-fk-b", "US01", "note", "乙的")
    letter_b = database.create_user_letter(
        "rev-fk-b", "US01", "乙的信", "2999-01-01", False)
    conn = database.connect()
    try:
        # Usage binding another tenant's letter.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO memory_usage (letter_id, memory_id,"
                " device_id, character_id, injected_at)"
                " VALUES (?, ?, 'rev-fk-a', 'US01', '2026-01-01')",
                (letter_b["id"], mine["id"]))
        conn.rollback()
        # Usage binding another memory's revision.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO memory_usage (memory_id, device_id,"
                " character_id, revision_id, injected_at)"
                " VALUES (?, 'rev-fk-a', 'US01', ?, '2026-01-01')",
                (mine["id"], other["current_revision_id"]))
        conn.rollback()
        # Correction log aimed at a foreign memory via target.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO correction_log (device_id, character_id,"
                " target_memory_id, result, created_at)"
                " VALUES ('rev-fk-a', 'US01', ?, 'applied',"
                " '2026-01-01')", (other["id"],))
        conn.rollback()
        # Correction log new_revision of another memory.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO correction_log (device_id, character_id,"
                " target_memory_id, new_revision_id, result,"
                " created_at) VALUES ('rev-fk-a', 'US01', ?, ?,"
                " 'applied', '2026-01-01')",
                (mine["id"], other["current_revision_id"]))
        conn.rollback()
        # Usage binding another tenant's correction.
        cur = conn.execute(
            "INSERT INTO correction_log (device_id, character_id,"
            " target_memory_id, result, created_at)"
            " VALUES ('rev-fk-b', 'US01', ?, 'applied', '2026-01-01')",
            (other["id"],))
        correction_b = cur.lastrowid
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO memory_usage (memory_id, device_id,"
                " character_id, correction_id, injected_at)"
                " VALUES (?, 'rev-fk-a', 'US01', ?, '2026-01-01')",
                (mine["id"], correction_b))
        conn.rollback()
    finally:
        conn.close()
    # Foreign proposal audits via attempted id, target stays NULL.
    outcome = database.apply_correction_proposals(
        "rev-fk-a", "US01",
        [{"target_memory_id": other["id"], "text": "改掉",
          "correction_type": "correction"}])
    assert outcome["pending"] == 1
    with database.connect() as conn:
        row = conn.execute(
            "SELECT target_memory_id, attempted_target_memory_id"
            " FROM correction_log WHERE device_id = 'rev-fk-a'"
            " ORDER BY correction_id DESC LIMIT 1").fetchone()
    assert row[0] is None and row[1] == other["id"]


def test_usage_correction_fk_migration_from_old_shape(isolated_db):
    device = "rev-fk-migrate"
    memory = database.create_memory(device, "US01", "note", "存量")
    conn = database.connect()
    conn.isolation_level = None
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE memory_usage")
        conn.execute("DROP TABLE correction_log")
        conn.executescript("""
        CREATE TABLE memory_usage (
            usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
            letter_id INTEGER, memory_id INTEGER NOT NULL,
            device_id TEXT NOT NULL, character_id TEXT NOT NULL,
            revision_id INTEGER, injected_at TEXT NOT NULL,
            injection_rank INTEGER, confidence_at_use TEXT,
            status_at_use TEXT, claimed_usage INTEGER,
            usage_validation TEXT,
            user_corrected INTEGER NOT NULL DEFAULT 0,
            correction_id INTEGER,
            FOREIGN KEY (memory_id, device_id, character_id)
                REFERENCES memories (id, device_id, character_id));
        CREATE TABLE correction_log (
            correction_id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL, character_id TEXT NOT NULL,
            target_memory_id INTEGER, new_revision_id INTEGER,
            trigger_letter_ids TEXT NOT NULL DEFAULT '[]',
            correction_type TEXT, result TEXT NOT NULL,
            user_confirmed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL);
        """)
        # Orphan letter pointer + foreign correction target.
        conn.execute(
            "INSERT INTO memory_usage (letter_id, memory_id,"
            " device_id, character_id, injected_at)"
            " VALUES (999999, ?, ?, 'US01', '2026-01-01')",
            (memory["id"], device))
        conn.execute(
            "INSERT INTO correction_log (device_id, character_id,"
            " target_memory_id, result, created_at)"
            " VALUES (?, 'US01', 888888, 'correction_pending',"
            " '2026-01-01')", (device,))
    finally:
        conn.close()
    database.init_db()  # rebuild migration runs
    with database.connect() as conn:
        usage_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table'"
            " AND name='memory_usage'").fetchone()[0]
        assert "REFERENCES correction_log" in usage_sql
        assert "REFERENCES letters" in usage_sql
        row = conn.execute(
            "SELECT letter_id FROM memory_usage"
            " WHERE device_id = ?", (device,)).fetchone()
        assert row[0] is None  # orphan pointer sanitized, row kept
        log = conn.execute(
            "SELECT target_memory_id, attempted_target_memory_id"
            " FROM correction_log WHERE device_id = ?",
            (device,)).fetchone()
        assert log[0] is None and log[1] == 888888
        assert conn.execute(
            "PRAGMA foreign_key_check").fetchall() == []


# ---- multi-value subject validation ----

def test_correction_multi_value_subject_consistency(isolated_db):
    device = "rev-subject"
    cat = database.create_memory(
        device, "US01", "note", "咪咪三岁", entity="user",
        fact_key="pet", subject_label="咪咪")
    # Re-attributing to a different subject is refused.
    outcome = database.apply_correction_proposals(
        device, "US01",
        [{"target_memory_id": cat["id"], "text": "大黄三岁",
          "fact_key": "pet", "subject_label": "大黄",
          "correction_type": "correction"}])
    assert outcome["applied"] == 0 and outcome["pending"] == 1
    assert database.get_memory(cat["id"])["text"] == "咪咪三岁"
    # Same subject applies and keeps the subject_id.
    outcome = database.apply_correction_proposals(
        device, "US01",
        [{"target_memory_id": cat["id"], "text": "咪咪四岁",
          "fact_key": "pet", "subject_label": "咪咪",
          "correction_type": "correction"}])
    assert outcome["applied"] == 1
    current = database.get_memory(cat["id"])
    assert current["text"] == "咪咪四岁"
    assert current["subject_id"] == cat["subject_id"]
    # Multi-value without any subject cannot land.
    plain = database.create_memory(device, "US01", "note", "无主体")
    outcome = database.apply_correction_proposals(
        device, "US01",
        [{"target_memory_id": plain["id"], "text": "某只猫五岁",
          "fact_key": "pet", "correction_type": "correction"}])
    assert outcome["applied"] == 0 and outcome["pending"] == 1
    # Subject supplied for a single-value fact is inconsistent.
    outcome = database.apply_correction_proposals(
        device, "US01",
        [{"target_memory_id": plain["id"], "text": "他住在吉隆坡",
          "fact_key": "primary_residence", "subject_label": "咪咪",
          "correction_type": "correction"}])
    assert outcome["applied"] == 0 and outcome["pending"] == 1
    assert database.get_memory(plain["id"])["text"] == "无主体"


# ---- merge memory_settings fail-closed ----

def test_merge_memory_settings_max_disabled(isolated_db):
    database.get_or_create_device("rev-merge-src",
                                  birth_date="1990-01-01")
    database.get_or_create_device("rev-merge-tgt",
                                  birth_date="1990-01-01")
    database.set_memory_disabled_all("rev-merge-src", "US01", True)
    database.set_memory_disabled_all("rev-merge-tgt", "US01", False)
    database.merge_device_data("rev-merge-src", "rev-merge-tgt")
    assert database.memory_disabled_all("rev-merge-tgt", "US01") is True
    # And the other direction: target stopped, source enabled.
    database.get_or_create_device("rev-merge-src2",
                                  birth_date="1990-01-01")
    database.set_memory_disabled_all("rev-merge-src2", "US01", False)
    database.merge_device_data("rev-merge-src2", "rev-merge-tgt")
    assert database.memory_disabled_all("rev-merge-tgt", "US01") is True


# ---- dual-review round 2: restore symmetry + writer writeback ----

def test_letter_delete_restores_evidence_memory_descendants(
        isolated_db, monkeypatch):
    # L --memory_sources--> A --lineage--> B, deliberately NO
    # L -> A lineage edge. Isolation reaches B through A; the
    # post-commit restore must traverse symmetrically or B stays
    # deletion_pending forever (P1-1).
    device = "rev-evidence-descendant-restore"
    letter = database.create_user_letter(
        device, "US01", "我住在新加坡，养了一只猫。", "2999-01-01", False)
    mem_a = database.create_memory(
        device, "US01", "profile", "他住在新加坡",
        source_letter_ids=[letter["id"]])
    mem_b = database.create_memory(
        device, "US01", "note", "他周末常去植物园")
    eligibility.evaluate_letter(
        {"id": letter["id"], "direction": "user",
         "text": "我住在新加坡，养了一只猫。"})
    eligibility.evaluate_text(mem_a["id"], "memory", mem_a["text"])
    eligibility.evaluate_text(mem_b["id"], "memory", mem_b["text"])
    eligibility.add_lineage_edge(
        mem_b["id"], "memory", mem_a["id"], "memory")
    summary_id = eligibility.persona_summary_id(device, "US01")
    eligibility.evaluate_text(summary_id, "persona_summary", "摘要")
    eligibility.add_lineage_edge(
        summary_id, "persona_summary", letter["id"], "letter")
    assert eligibility.is_eligible(mem_a["id"], "memory")
    assert eligibility.is_eligible(mem_b["id"], "memory")

    _unreachable_object_store(monkeypatch)
    with pytest.raises(tombstones.DeletionNotCommitted):
        database.delete_letter_for_device(device, letter["id"])
    for mid in (mem_a["id"], mem_b["id"]):
        record = eligibility.get_eligibility(mid, "memory")
        assert record["eligibility"] == "pending"
        assert record["reason_code"] == "deletion_pending"

    monkeypatch.delenv("PENPAL_TOMBSTONE_OBJECT_ENDPOINT")
    monkeypatch.delenv("PENPAL_TOMBSTONE_OBJECT_BUCKET")
    assert database.delete_letter_for_device(device, letter["id"])
    # Both A and its lineage descendant B are restored; the
    # summary stays pending until republished.
    assert eligibility.is_eligible(mem_a["id"], "memory")
    assert eligibility.is_eligible(mem_b["id"], "memory")
    summary_record = eligibility.get_eligibility(
        summary_id, "persona_summary")
    assert summary_record["eligibility"] == "pending"


def test_cross_deletion_does_not_restore_other_pending_isolation(
        isolated_db, monkeypatch):
    # L1 and L2 both evidence A (memory_sources only, no lineage
    # edges from either letter); B derives from A via lineage.
    # L1's deletion fails to commit (A/B quarantined), then L2's
    # deletion commits: that must NOT lift L1's isolation. Only
    # when L1's own deletion finally commits do A/B restore.
    device = "rev-cross-deletion-restore"
    letter1 = database.create_user_letter(
        device, "US01", "我住在新加坡。", "2999-01-01", False)
    letter2 = database.create_user_letter(
        device, "US01", "我确实住在新加坡，养了一只猫。",
        "2999-01-01", False)
    mem_a = database.create_memory(
        device, "US01", "profile", "他住在新加坡",
        source_letter_ids=[letter1["id"], letter2["id"]])
    mem_b = database.create_memory(
        device, "US01", "note", "他周末常去植物园")
    for letter, text in ((letter1, "我住在新加坡。"),
                         (letter2, "我确实住在新加坡，养了一只猫。")):
        eligibility.evaluate_letter(
            {"id": letter["id"], "direction": "user", "text": text})
    eligibility.evaluate_text(mem_a["id"], "memory", mem_a["text"])
    eligibility.evaluate_text(mem_b["id"], "memory", mem_b["text"])
    eligibility.add_lineage_edge(
        mem_b["id"], "memory", mem_a["id"], "memory")
    assert eligibility.is_eligible(mem_a["id"], "memory")
    assert eligibility.is_eligible(mem_b["id"], "memory")

    _unreachable_object_store(monkeypatch)
    with pytest.raises(tombstones.DeletionNotCommitted):
        database.delete_letter_for_device(device, letter1["id"])
    for mid in (mem_a["id"], mem_b["id"]):
        record = eligibility.get_eligibility(mid, "memory")
        assert record["eligibility"] == "pending"
        assert record["reason_code"] == "deletion_pending"

    monkeypatch.delenv("PENPAL_TOMBSTONE_OBJECT_ENDPOINT")
    monkeypatch.delenv("PENPAL_TOMBSTONE_OBJECT_BUCKET")
    # L2 commits while L1 is still deletion-pending: A still
    # cites L1 as remaining evidence, so neither A nor its
    # lineage descendant B may restore.
    assert database.delete_letter_for_device(device, letter2["id"])
    for mid in (mem_a["id"], mem_b["id"]):
        record = eligibility.get_eligibility(mid, "memory")
        assert record["eligibility"] == "pending", record
        assert record["reason_code"] == "deletion_pending"
        assert not eligibility.is_eligible(mid, "memory")
    assert eligibility.filter_eligible_memories(
        database.list_memories(device, "US01")) == []

    # L1's own deletion commits: remaining evidence is gone,
    # A re-evaluates and both restore.
    assert database.delete_letter_for_device(device, letter1["id"])
    assert eligibility.is_eligible(mem_a["id"], "memory")
    assert eligibility.is_eligible(mem_b["id"], "memory")


def test_supersede_writer_writes_back_source_revisions(isolated_db):
    # The supersede writer moves the old fact's revision pointer
    # inside the publish transaction; the new revision must be
    # written back into source_memory_revisions on commit, or
    # the summary publish later in the same batch TOCTOU-fails
    # against the stale prompt-stage revision.
    device = "rev-writer-writeback"
    old = database.create_memory(
        device, "US01", "profile", "他住在新加坡", importance=0.9,
        entity="user", fact_key="primary_residence")
    eligibility.evaluate_text(old["id"], "memory", old["text"])
    letter = database.create_user_letter(
        device, "US01", "我搬到吉隆坡了。", "2999-01-01", False)
    eligibility.evaluate_letter(
        {"id": letter["id"], "direction": "user",
         "text": "我搬到吉隆坡了。"})
    snapshot = eligibility.snapshot_versions(
        [(letter["id"], "letter"), (old["id"], "memory")])
    revisions = {int(old["id"]): old["current_revision_id"]}
    applied = evolution._apply_llm_consolidation(
        device, "US01",
        {"memories": [{
            "kind": "profile", "text": "他住在吉隆坡",
            "emotion": None, "importance": 0.9, "entity": "user",
            "fact_key": "primary_residence",
            "confidence": "high", "update_reason": "new_period",
            "valid_from": "2026-12-01"}],
         "persona_summary": "他刚搬到吉隆坡。"},
        source_letter_ids=[letter["id"]],
        source_memory_ids=[old["id"]], snapshot=snapshot,
        evidence_letter_ids=[letter["id"]],
        source_memory_revisions=revisions)
    assert applied["publish_failed"] == 0, applied
    assert applied["superseded"] == 1
    assert applied["persona_updated"] is True
    current_old = database.get_memory(old["id"])
    assert current_old["status"] == "superseded"
    assert revisions[int(old["id"])] == \
        current_old["current_revision_id"]


# ---- dual-review round 4: recovery entry + current-revision evidence ----

def test_source_eligibility_restored_reevaluates_deletion_pending(
        isolated_db, monkeypatch):
    # L's deletion cannot commit (A/B quarantined), then an admin
    # restores L to eligible WITHOUT any deletion event: A and its
    # lineage descendant B must come back in the same transaction,
    # not stay deletion_pending forever (P1). Other-reason pending
    # and crisis ineligible records are never loosened, and the
    # public entry point is idempotent.
    device = "rev-source-restored"
    letter = database.create_user_letter(
        device, "US01", "我住在新加坡。", "2999-01-01", False)
    mem_a = database.create_memory(
        device, "US01", "profile", "他住在新加坡",
        source_letter_ids=[letter["id"]])
    mem_b = database.create_memory(
        device, "US01", "note", "他周末常去植物园")
    mem_other_pending = database.create_memory(
        device, "US01", "note", "另一条待定记忆")
    mem_crisis = database.create_memory(
        device, "US01", "note", "不应恢复的记忆")
    eligibility.evaluate_letter(
        {"id": letter["id"], "direction": "user",
         "text": "我住在新加坡。"})
    for mem in (mem_a, mem_b, mem_other_pending, mem_crisis):
        eligibility.evaluate_text(mem["id"], "memory", mem["text"])
    eligibility.add_lineage_edge(
        mem_b["id"], "memory", mem_a["id"], "memory")
    eligibility.set_eligibility(
        mem_other_pending["id"], "memory", eligibility.PENDING,
        reason_code="manual_review")
    eligibility.set_eligibility(
        mem_crisis["id"], "memory", eligibility.INELIGIBLE,
        reason_code="crisis_content")

    _unreachable_object_store(monkeypatch)
    with pytest.raises(tombstones.DeletionNotCommitted):
        database.delete_letter_for_device(device, letter["id"])
    for mid in (mem_a["id"], mem_b["id"]):
        record = eligibility.get_eligibility(mid, "memory")
        assert record["eligibility"] == "pending"
        assert record["reason_code"] == "deletion_pending"

    # No deletion event: explicit eligibility restoration only.
    eligibility.set_eligibility(
        letter["id"], "letter", eligibility.ELIGIBLE,
        reason_code="manual_restore")
    assert eligibility.is_eligible(mem_a["id"], "memory")
    assert eligibility.is_eligible(mem_b["id"], "memory")
    other = eligibility.get_eligibility(
        mem_other_pending["id"], "memory")
    assert other["eligibility"] == "pending"
    assert other["reason_code"] == "manual_review"
    crisis = eligibility.get_eligibility(mem_crisis["id"], "memory")
    assert crisis["eligibility"] == "ineligible"

    # Idempotent: a second explicit re-evaluation restores
    # nothing and bumps no versions.
    versions = {
        mid: eligibility.get_eligibility(mid, "memory")
        ["eligibility_version"]
        for mid in (mem_a["id"], mem_b["id"])}
    assert database.reevaluate_deletion_pending_memories() == []
    assert {
        mid: eligibility.get_eligibility(mid, "memory")
        ["eligibility_version"]
        for mid in (mem_a["id"], mem_b["id"])} == versions


def test_historical_revision_evidence_does_not_block_restore(
        isolated_db):
    # Revision 1 cites L1, current revision 2 cites only L2.
    # L1 pending is audit history, not a live dependency: A (and
    # lineage descendant B) restore while L1 stays pending, both
    # via the recovery entry and via L2's committed deletion.
    device = "rev-historical-evidence"
    letter1 = database.create_user_letter(
        device, "US01", "旧信。", "2999-01-01", False)
    letter2 = database.create_user_letter(
        device, "US01", "新信。", "2999-01-01", False)
    mem_a = database.create_memory(
        device, "US01", "profile", "他住在新加坡",
        source_letter_ids=[letter1["id"]])
    mem_a = database.append_memory_revision(
        mem_a["id"], {"text": "他住在新加坡，养了一只猫"},
        source_letter_ids=[letter2["id"]])
    mem_b = database.create_memory(
        device, "US01", "note", "他周末常去植物园")
    for letter, text in ((letter1, "旧信。"), (letter2, "新信。")):
        eligibility.evaluate_letter(
            {"id": letter["id"], "direction": "user", "text": text})
    eligibility.evaluate_text(mem_a["id"], "memory", mem_a["text"])
    eligibility.evaluate_text(mem_b["id"], "memory", mem_b["text"])
    eligibility.add_lineage_edge(
        mem_b["id"], "memory", mem_a["id"], "memory")
    with database.connect() as conn:
        rows = conn.execute(
            "SELECT revision_id, source_letter_id FROM memory_sources"
            " WHERE memory_id = ? ORDER BY revision_id",
            (mem_a["id"],)).fetchall()
    assert [r[1] for r in rows] == [letter1["id"], letter2["id"]]
    assert rows[-1][0] == mem_a["current_revision_id"]

    eligibility.set_eligibility(
        letter1["id"], "letter", eligibility.PENDING,
        reason_code="deletion_pending")
    for mem in (mem_a, mem_b):
        eligibility.set_eligibility(
            mem["id"], "memory", eligibility.PENDING,
            reason_code="deletion_pending")
    restored = database.reevaluate_deletion_pending_memories()
    assert set(restored) == {str(mem_a["id"]), str(mem_b["id"])}
    assert eligibility.is_eligible(mem_a["id"], "memory")
    assert eligibility.is_eligible(mem_b["id"], "memory")
    assert eligibility.get_eligibility(
        letter1["id"], "letter")["eligibility"] == "pending"

    # Same semantics through L2's committed deletion: historical
    # L1 evidence (still pending) does not block the restore.
    for mem in (mem_a, mem_b):
        eligibility.set_eligibility(
            mem["id"], "memory", eligibility.PENDING,
            reason_code="deletion_pending")
    assert database.delete_letter_for_device(device, letter2["id"])
    assert eligibility.is_eligible(mem_a["id"], "memory")
    assert eligibility.is_eligible(mem_b["id"], "memory")
    assert eligibility.get_eligibility(
        letter1["id"], "letter")["eligibility"] == "pending"


def test_deletion_pending_diamond_and_crisis_ancestor_fail_closed(
        isolated_db):
    # Diamond A -> B/C -> D with C blocked: D must not restore.
    # Once C's source recovers, the whole diamond restores via
    # the fixpoint. A crisis-text ancestor restored in the same
    # pass is tightened to ineligible and its descendant never
    # becomes injectable.
    device = "rev-diamond-restore"
    letter = database.create_user_letter(
        device, "US01", "我住在新加坡。", "2999-01-01", False)
    mems = {}
    for name in ("a", "b", "c", "d"):
        mems[name] = database.create_memory(
            device, "US01", "note", f"记忆{name}")
        eligibility.evaluate_text(
            mems[name]["id"], "memory", mems[name]["text"])
    eligibility.evaluate_letter(
        {"id": letter["id"], "direction": "user",
         "text": "我住在新加坡。"})
    eligibility.add_lineage_edge(
        mems["b"]["id"], "memory", mems["a"]["id"], "memory")
    eligibility.add_lineage_edge(
        mems["c"]["id"], "memory", mems["a"]["id"], "memory")
    eligibility.add_lineage_edge(
        mems["c"]["id"], "memory", letter["id"], "letter")
    eligibility.add_lineage_edge(
        mems["d"]["id"], "memory", mems["b"]["id"], "memory")
    eligibility.add_lineage_edge(
        mems["d"]["id"], "memory", mems["c"]["id"], "memory")
    eligibility.set_eligibility(
        letter["id"], "letter", eligibility.PENDING,
        reason_code="deletion_pending")
    for mem in mems.values():
        eligibility.set_eligibility(
            mem["id"], "memory", eligibility.PENDING,
            reason_code="deletion_pending")
    restored = database.reevaluate_deletion_pending_memories()
    assert set(restored) == {str(mems["a"]["id"]),
                             str(mems["b"]["id"])}
    for name in ("c", "d"):
        record = eligibility.get_eligibility(mems[name]["id"], "memory")
        assert record["eligibility"] == "pending"
        assert record["reason_code"] == "deletion_pending"
        assert not eligibility.is_eligible(mems[name]["id"], "memory")

    eligibility.set_eligibility(
        letter["id"], "letter", eligibility.ELIGIBLE,
        reason_code="manual_restore")
    for mem in mems.values():
        assert eligibility.is_eligible(mem["id"], "memory")

    crisis_mem = database.create_memory(
        device, "US01", "note", "他说他想自杀")
    child = database.create_memory(
        device, "US01", "note", "普通后代记忆")
    eligibility.add_lineage_edge(
        child["id"], "memory", crisis_mem["id"], "memory")
    for mem in (crisis_mem, child):
        eligibility.set_eligibility(
            mem["id"], "memory", eligibility.PENDING,
            reason_code="deletion_pending")
    database.reevaluate_deletion_pending_memories()
    assert eligibility.get_eligibility(
        crisis_mem["id"], "memory")["eligibility"] == "ineligible"
    assert not eligibility.is_eligible(crisis_mem["id"], "memory")
    assert not eligibility.is_eligible(child["id"], "memory")
    assert eligibility.filter_eligible_memories(
        [database.get_memory(child["id"])]) == []
