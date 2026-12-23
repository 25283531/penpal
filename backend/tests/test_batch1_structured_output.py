"""Batch 1 / L structured output (定稿 §3.2).

Strict schema validation replaces brace-truncation salvage in
consolidation: unknown fields rejected, one correction retry with
the validation errors, second failure queued in
consolidation_pending with no pseudo memories and no persona
update, and an idempotency ledger so the same job never applies
twice.
"""
import hashlib
import json
import os
import tempfile
from unittest.mock import patch

import pytest

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-batch1-l-test-")
os.environ["JWT_SECRET"] = "test-secret"

from app import consolidation_schema as schema  # noqa: E402
from app import database, eligibility, evolution, llm, scheduler  # noqa: E402

database.init_db()

ZH_LETTER = "我最近搬到了新城市，晚上常在阳台种薄荷，也开始每天晨跑了。"
VALID = json.dumps({
    "memories": [
        {"kind": "milestone", "text": "他搬到了新城市",
         "emotion": "开心", "importance": 0.8},
        {"kind": "insight", "text": "他用晨跑给自己打气",
         "importance": 0.6},
    ],
    "persona_summary": "我是他的笔友，记得他刚搬到新城市。",
}, ensure_ascii=False)


def _seed(device_id, summary="旧版摘要", source="rule"):
    letter = database.create_user_letter(
        device_id, "US01", ZH_LETTER, "2999-01-01", False)
    database.update_persona(device_id, "US01", {
        "summary": summary, "summary_source": source,
        "traits": {"warmth": 0.5, "pride": 0.5}})
    return letter


def _reset_last_run(device_id):
    # Re-present the same source letters to the next run (same
    # idempotency key), as a queue reprocessing / crash replay would.
    database.set_consolidation_last_run(
        device_id, "US01", "2000-01-01 00:00:00")


# ---------- schema: happy path + normalization ----------

def test_valid_output_normalized():
    data = schema.parse_and_validate(json.dumps({
        "memories": [
            {"kind": "note", "text": "  他喜欢薄荷  ",
             "emotion": None, "importance": 1},
            {"kind": "insight", "text": "他遇事沉稳",
             "emotion": "坚定"},
            {"kind": "emotion", "text": "他今天很开心",
             "emotion": "", "importance": 0},
        ],
        "persona_summary": "  摘要  ",
    }, ensure_ascii=False))
    assert data["persona_summary"] == "摘要"
    assert data["memories"][0] == {
        "kind": "note", "text": "他喜欢薄荷",
        "emotion": None, "importance": 1.0}
    # Insight emotion normalized away; missing importance defaults.
    assert data["memories"][1]["emotion"] is None
    assert data["memories"][1]["importance"] == schema.DEFAULT_IMPORTANCE
    assert data["memories"][2]["emotion"] is None
    assert data["memories"][2]["importance"] == 0.0


def test_empty_memories_and_summary_allowed():
    data = schema.parse_and_validate(
        '{"memories": [], "persona_summary": ""}')
    assert data == {"memories": [], "persona_summary": ""}


def test_memory_kinds_single_source_of_truth():
    assert set(database.MEMORY_KINDS) == set(schema.MEMORY_KINDS)


# ---------- strict parsing (no brace-truncation salvage) ----------

@pytest.mark.parametrize("raw", [
    '```json\n{"memories": [], "persona_summary": ""}\n```',
    '```\n{"memories": [], "persona_summary": ""}\n```',
    '  {"memories": [], "persona_summary": ""}  ',
])
def test_fence_and_whitespace_accepted(raw):
    assert schema.parse_and_validate(raw)["memories"] == []


@pytest.mark.parametrize("raw", [
    # Prose around the object: the old _clean_llm_output salvaged
    # this by slicing first { to last }; strict parsing rejects it.
    '好的，这是整理结果：{"memories": [], "persona_summary": ""}',
    '{"memories": [], "persona_summary": ""} 希望有帮助',
    '{"memories": [], "persona_summary": ""} {"memories": []}',
    '{"memories": [], "persona_summary": "",}',  # trailing comma
    '{"memories": [], "memories": [], "persona_summary": ""}',
    '{"memories": [{"kind": "note", "text": "x",'
    ' "importance": NaN}], "persona_summary": ""}',
    "not json at all",
    "",
    "[]",
    '"just a string"',
])
def test_non_strict_json_rejected(raw):
    with pytest.raises(schema.ConsolidationSchemaError):
        schema.parse_and_validate(raw)


# ---------- schema violations ----------

@pytest.mark.parametrize("payload,fragment", [
    ({"persona_summary": ""}, "memories: required"),
    ({"memories": []}, "persona_summary: required"),
    ({"memories": [], "persona_summary": "", "entity": "user"},
     "unknown field"),
    ({"memories": "nope", "persona_summary": ""}, "must be an array"),
    # Batch 2: entity/fact_key are now controlled fields; a truly
    # unknown memory field is still rejected, and a multi-value
    # fact_key without subject_label is rejected too.
    ({"memories": [{"kind": "note", "text": "x", "mood_score": 3}],
      "persona_summary": ""}, "unknown field"),
    ({"memories": [{"kind": "note", "text": "x", "fact_key": "pet"}],
      "persona_summary": ""}, "subject_label: required"),
    ({"memories": [{"text": "x"}], "persona_summary": ""},
     "kind: required"),
    ({"memories": [{"kind": "diary", "text": "x"}],
      "persona_summary": ""}, "kind: must be one of"),
    ({"memories": [{"kind": "note"}], "persona_summary": ""},
     "text: required"),
    ({"memories": [{"kind": "note", "text": "   "}],
      "persona_summary": ""}, "text: must be non-empty"),
    ({"memories": [{"kind": "note", "text": 42}],
      "persona_summary": ""}, "text: must be a string"),
    ({"memories": [{"kind": "note", "text": "x" * 201}],
      "persona_summary": ""}, "text: at most 200"),
    ({"memories": [{"kind": "note", "text": "x",
                    "emotion": "y" * 33}],
      "persona_summary": ""}, "emotion: at most 32"),
    ({"memories": [{"kind": "note", "text": "x", "emotion": 3}],
      "persona_summary": ""}, "emotion: must be a string or null"),
    ({"memories": [{"kind": "note", "text": "x",
                    "importance": "0.7"}],
      "persona_summary": ""}, "importance: must be a number"),
    ({"memories": [{"kind": "note", "text": "x", "importance": True}],
      "persona_summary": ""}, "importance: must be a number"),
    ({"memories": [{"kind": "note", "text": "x", "importance": 1.5}],
      "persona_summary": ""}, "importance: must be a number"),
    ({"memories": [{"kind": "note", "text": "x", "importance": -0.1}],
      "persona_summary": ""}, "importance: must be a number"),
    ({"memories": [{"kind": "note", "text": "x"}] * 6,
      "persona_summary": ""}, "at most 5 items"),
    ({"memories": [{"kind": "insight", "text": "a"},
                   {"kind": "insight", "text": "b"}],
      "persona_summary": ""}, "at most 1 insight"),
    ({"memories": ["not-an-object"], "persona_summary": ""},
     "must be an object"),
    ({"memories": [], "persona_summary": None},
     "persona_summary: must be a string"),
    ({"memories": [], "persona_summary": "摘" * 201},
     "persona_summary: at most 200"),
])
def test_schema_violations_rejected(payload, fragment):
    with pytest.raises(schema.ConsolidationSchemaError) as exc:
        schema.validate_consolidation(payload)
    assert fragment in str(exc.value)


def test_english_caps_are_wider():
    payload = {"memories": [{"kind": "note", "text": "x" * 240}],
               "persona_summary": "y" * 480}
    schema.validate_consolidation(payload, language="en")
    with pytest.raises(schema.ConsolidationSchemaError):
        schema.validate_consolidation(payload)  # Chinese caps


def test_all_errors_collected_without_echoing_values():
    with pytest.raises(schema.ConsolidationSchemaError) as exc:
        schema.validate_consolidation({
            "memories": [{"kind": "diary", "text": "SECRET-MARKER",
                          "importance": 9}],
            "persona_summary": 1,
            "bogus": True,
        })
    errors = exc.value.errors
    assert len(errors) >= 4
    assert "SECRET-MARKER" not in str(exc.value)


def test_idempotency_key_and_job_id_stable():
    key = schema.idempotency_key("dev", "US01", [3, 1])
    assert key == schema.idempotency_key("dev", "US01", [1, 3])
    assert key != schema.idempotency_key("dev", "US01", [1, 4])
    assert key != schema.idempotency_key("other", "US01", [1, 3])
    assert schema.job_id_for(key) == schema.job_id_for(key)


# ---------- integration: retry / pending / idempotency ----------

def test_correction_retry_recovers_and_records_applied():
    device = "batch1-l-retry"
    letter = _seed(device)
    calls = []

    def fake(system, user, **kw):
        calls.append(user)
        if len(calls) == 1:
            return "整理如下：" + VALID  # prose prefix: strict reject
        return VALID

    with patch("app.evolution.chat_complete", side_effect=fake):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "done" and out["pending"] is False
    assert out["memories_added"] == 2 and out["persona_updated"]
    assert len(calls) == 2
    # Correction retry carries the validation error + contract.
    assert "未通过严格 Schema 校验" in calls[1]
    assert "not strict JSON" in calls[1]
    texts = [m["text"] for m in database.list_memories(device, "US01")]
    assert "他搬到了新城市" in texts
    persona = database.get_persona(device, "US01")
    assert "刚搬到新城市" in persona["summary"]
    assert database.list_consolidation_pending(device, "US01") == []
    applied = database.get_consolidation_applied(out["idempotency_key"])
    assert applied["job_id"] == out["job_id"]
    assert applied["source_letter_ids"] == [letter["id"]]
    assert applied["extractor_version"] == schema.EXTRACTOR_VERSION
    assert applied["prompt_version"] == schema.PROMPT_VERSION
    assert applied["schema_version"] == schema.SCHEMA_VERSION
    assert applied["result_hash"] == hashlib.sha256(
        VALID.encode("utf-8")).hexdigest()
    assert applied["memories_added"] == 2


def test_double_failure_queues_pending_without_side_effects():
    device = "batch1-l-pending"
    letter = _seed(device)
    # Existing low-emotion memory would normally nudge warmth;
    # a pending job must not touch persona at all.
    database.create_memory(device, "US01", "emotion", "他前几天有点低落",
                           importance=0.6, emotion="低落")
    bad = json.dumps({
        "memories": [{"kind": "diary", "text": "伪记忆"}],
        "persona_summary": "伪摘要",
    }, ensure_ascii=False)
    with patch("app.evolution.chat_complete", return_value=bad) as mock:
        out = evolution.run_consolidation(device, "US01", force=True)
    assert mock.call_count == 2  # initial + one correction retry
    assert out["status"] == "pending" and out["pending"] is True
    assert out["memories_added"] == 0 and not out["persona_updated"]
    texts = [m["text"] for m in database.list_memories(device, "US01")]
    assert texts == ["他前几天有点低落"]  # no pseudo memory
    persona = database.get_persona(device, "US01")
    assert persona["summary"] == "旧版摘要"  # fallback suppressed
    assert persona["summary_source"] == "rule"
    assert persona["traits"]["warmth"] == 0.5
    pending = database.list_consolidation_pending(device, "US01")
    assert len(pending) == 1
    row = pending[0]
    assert row["job_id"] == out["job_id"]
    assert row["idempotency_key"] == out["idempotency_key"]
    assert row["source_letter_ids"] == [letter["id"]]
    assert row["extractor_version"] == schema.EXTRACTOR_VERSION
    assert row["prompt_version"] == schema.PROMPT_VERSION
    assert row["schema_version"] == schema.SCHEMA_VERSION
    assert row["result_hash"] == hashlib.sha256(
        bad.encode("utf-8")).hexdigest()
    assert "attempt 1" in row["error_reason"]
    assert "attempt 2" in row["error_reason"]
    assert "伪记忆" not in row["error_reason"]
    assert row["attempts"] == 1 and row["status"] == "pending"

    # Re-presenting the same job failing again bumps attempts on
    # the same row — no duplicate pending record, still no writes.
    _reset_last_run(device)
    with patch("app.evolution.chat_complete", return_value=bad):
        out2 = evolution.run_consolidation(device, "US01", force=True)
    assert out2["status"] == "pending"
    assert out2["idempotency_key"] == out["idempotency_key"]
    pending = database.list_consolidation_pending(device, "US01")
    assert len(pending) == 1 and pending[0]["attempts"] == 2
    assert len(database.list_memories(device, "US01")) == 1

    # Same job finally succeeding applies once and clears pending.
    _reset_last_run(device)
    with patch("app.evolution.chat_complete", return_value=VALID):
        out3 = evolution.run_consolidation(device, "US01", force=True)
    assert out3["status"] == "done" and out3["memories_added"] == 2
    assert database.list_consolidation_pending(device, "US01") == []
    assert len(database.list_memories(device, "US01")) == 3


def test_idempotent_replay_never_rewrites_memories():
    device = "batch1-l-replay"
    _seed(device)
    with patch("app.evolution.chat_complete", return_value=VALID):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "done" and out["memories_added"] == 2
    before_texts = sorted(
        m["text"] for m in database.list_memories(device, "US01"))
    before_summary = database.get_persona(device, "US01")["summary"]

    # Same source letters + same versions => same idempotency key:
    # replay must not even call the LLM, let alone write again.
    _reset_last_run(device)
    other = json.dumps({
        "memories": [{"kind": "note", "text": "重跑不该写入的记忆",
                      "importance": 0.9}],
        "persona_summary": "重跑不该写入的摘要",
    }, ensure_ascii=False)
    with patch("app.evolution.chat_complete",
               return_value=other) as mock:
        out2 = evolution.run_consolidation(device, "US01", force=True)
    assert mock.call_count == 0
    assert out2["status"] == "done" and out2["idempotent_replay"]
    assert out2["memories_added"] == 0
    assert out2["idempotency_key"] == out["idempotency_key"]
    assert sorted(m["text"] for m in
                  database.list_memories(device, "US01")) == before_texts
    assert database.get_persona(device, "US01")["summary"] == before_summary


def test_provider_failure_first_call_keeps_legacy_behaviour():
    device = "batch1-l-provider"
    _seed(device, summary="我是他的笔友。", source="llm")

    def boom(*a, **kw):
        raise llm.LLMError("provider down")

    with patch("app.evolution.chat_complete", side_effect=boom):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "done" and out["pending"] is False
    assert database.list_consolidation_pending(device, "US01") == []
    persona = database.get_persona(device, "US01")
    assert persona["summary"] == "我是他的笔友。"


def test_provider_failure_on_correction_retry_queues_pending():
    device = "batch1-l-retry-provider"
    _seed(device)
    calls = []

    def fake(system, user, **kw):
        calls.append(user)
        if len(calls) == 1:
            return '{"memories": [{"kind": "diary", "text": "x"}],' \
                   ' "persona_summary": ""}'
        raise llm.LLMError("provider down")

    with patch("app.evolution.chat_complete", side_effect=fake):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "pending"
    assert database.list_memories(device, "US01") == []
    assert database.get_persona(device, "US01")["summary"] == "旧版摘要"
    pending = database.list_consolidation_pending(device, "US01")
    assert len(pending) == 1
    assert "correction retry provider error" in pending[0]["error_reason"]


def test_fenced_valid_output_applies_in_one_call():
    device = "batch1-l-fence"
    _seed(device)
    with patch("app.evolution.chat_complete",
               return_value="```json\n" + VALID + "\n```") as mock:
        out = evolution.run_consolidation(device, "US01", force=True)
    assert mock.call_count == 1
    assert out["status"] == "done" and out["memories_added"] == 2


# ---------- review round 2 A: pending consumer + idempotent retry ----------
# Note: the queue is global and other tests may leave rows in it, so
# counts are asserted as >= where the queue is shared; every
# device-scoped outcome (resolved row, memories, summary) is exact.

_BAD = json.dumps({
    "memories": [{"kind": "diary", "text": "伪记忆"}],
    "persona_summary": "伪摘要",
}, ensure_ascii=False)


def _queue_pending(device):
    letter = _seed(device)
    with patch("app.evolution.chat_complete", return_value=_BAD):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "pending", out
    assert len(database.list_consolidation_pending(device, "US01")) == 1
    return letter, out


def test_pending_consumer_end_to_end_resolves():
    device = "batch1-pending-consumer-e2e"
    _letter, queued = _queue_pending(device)
    with patch("app.evolution.chat_complete", return_value=VALID):
        counts = evolution.process_consolidation_pending(limit=50)
    assert counts["resolved"] >= 1
    assert counts["processed"] >= 1
    assert database.list_consolidation_pending(device, "US01") == []
    assert database.get_consolidation_applied(
        queued["idempotency_key"]) is not None
    texts = sorted(m["text"]
                   for m in database.list_memories(device, "US01"))
    assert texts == ["他搬到了新城市", "他用晨跑给自己打气"]
    assert "刚搬到新城市" in database.get_persona(
        device, "US01")["summary"]
    # Re-running the consumer never duplicates the applied job.
    with patch("app.evolution.chat_complete", return_value=VALID):
        evolution.process_consolidation_pending(limit=50)
    assert len(database.list_memories(device, "US01")) == 2


def test_pending_retry_republishes_unpublished_memory_no_duplicate():
    """Publish failed for every derived object (source went pending
    mid-generation): the retry re-publishes the SAME memory rows."""
    device = "batch1-pending-republish"
    letter = _seed(device)

    def fake_chat(system, user, **kw):
        eligibility.set_eligibility(
            letter["id"], "letter", "pending", reason_code="under_review")
        return VALID

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "pending", out
    memories = database.list_memories(device, "US01")
    assert len(memories) == 2
    assert all(not eligibility.is_eligible(m["id"], "memory")
               for m in memories)
    assert database.get_persona(device, "US01")["summary"] == "旧版摘要"

    eligibility.set_eligibility(letter["id"], "letter", "eligible")
    with patch("app.evolution.chat_complete", return_value=VALID):
        counts = evolution.process_consolidation_pending(limit=50)
    assert counts["resolved"] >= 1
    assert database.list_consolidation_pending(device, "US01") == []
    memories_after = database.list_memories(device, "US01")
    assert len(memories_after) == 2  # re-published, not duplicated
    assert {m["id"] for m in memories_after} == \
        {m["id"] for m in memories}
    assert all(eligibility.is_eligible(m["id"], "memory")
               for m in memories_after)
    assert "刚搬到新城市" in database.get_persona(
        device, "US01")["summary"]


def test_pending_retry_after_partial_publish_no_duplicate():
    """Memories published, summary publish failed once: the retry
    skips the eligible memories and only completes the summary."""
    device = "batch1-pending-partial"
    _seed(device)
    summary_id = eligibility.persona_summary_id(device, "US01")
    real_commit = eligibility.commit_lineage_and_publish
    state = {"failed": False}

    def flaky_commit(derived_id, derived_type, *args, **kwargs):
        if derived_type == "persona_summary" \
                and str(derived_id) == summary_id \
                and not state["failed"]:
            state["failed"] = True
            return False
        return real_commit(derived_id, derived_type, *args, **kwargs)

    with patch("app.evolution.chat_complete", return_value=VALID), \
            patch("app.eligibility.commit_lineage_and_publish",
                  side_effect=flaky_commit):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "pending", out
    memories = database.list_memories(device, "US01")
    assert len(memories) == 2
    assert all(eligibility.is_eligible(m["id"], "memory")
               for m in memories)
    assert database.get_persona(device, "US01")["summary"] == "旧版摘要"
    assert len(database.list_consolidation_pending(device, "US01")) == 1

    with patch("app.evolution.chat_complete", return_value=VALID):
        counts = evolution.process_consolidation_pending(limit=50)
    assert counts["resolved"] >= 1
    assert database.list_consolidation_pending(device, "US01") == []
    assert len(database.list_memories(device, "US01")) == 2
    assert "刚搬到新城市" in database.get_persona(
        device, "US01")["summary"]


def test_pending_provider_failure_bumps_attempts():
    device = "batch1-pending-provider-bump"
    _queue_pending(device)
    before = database.list_consolidation_pending(device, "US01")[0]
    assert before["attempts"] == 1

    def boom(*a, **kw):
        raise llm.LLMError("provider down")

    with patch("app.evolution.chat_complete", side_effect=boom):
        counts = evolution.process_consolidation_pending(limit=50)
    assert counts["failed"] >= 1
    row = database.list_consolidation_pending(device, "US01")[0]
    assert row["attempts"] == before["attempts"] + 1
    assert "provider unavailable" in row["error_reason"]
    assert database.list_memories(device, "US01") == []


def test_pending_attempts_cap_skips_and_stays_visible():
    device = "batch1-pending-cap"
    letter = database.create_user_letter(
        device, "US01", "上限标记薄荷XYZ，这封信只属于上限测试。",
        "2999-01-01", False)
    database.update_persona(device, "US01", {
        "summary": "旧版摘要", "summary_source": "rule"})
    with patch("app.evolution.chat_complete", return_value=_BAD):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "pending", out
    conn = database.connect()
    try:
        conn.execute(
            "UPDATE consolidation_pending SET attempts = ?"
            " WHERE device_id = ?",
            (evolution.CONSOLIDATION_PENDING_MAX_ATTEMPTS, device))
        conn.commit()
    finally:
        conn.close()

    prompts = []

    def fake_chat(system, user, **kw):
        prompts.append(user)
        return VALID

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        counts = evolution.process_consolidation_pending(limit=50)
    assert counts["skipped"] >= 1
    # The capped job was never even sent to the LLM...
    assert all("上限标记薄荷XYZ" not in p for p in prompts)
    # ...and its row remains visible, attempts untouched.
    rows = database.list_consolidation_pending(device, "US01")
    assert len(rows) == 1
    assert rows[0]["attempts"] == \
        evolution.CONSOLIDATION_PENDING_MAX_ATTEMPTS
    assert rows[0]["source_letter_ids"] == [letter["id"]]


def _fake_reply_result(day=None, process_fn=None,
                       generation_budget=None):
    return {"day": day or "2026-12-22", "devices": 0, "processed": 0,
            "replied": 0, "queued": 0, "failed": 0,
            "llm_unavailable": False, "error_counts": {}, "details": []}


def test_scheduler_pass_processes_pending_and_counts_in_result():
    device = "batch1-pending-scheduler"
    _queue_pending(device)
    with patch("app.scheduler.process_all_due_replies",
               side_effect=_fake_reply_result), \
            patch("app.evolution.chat_complete", return_value=VALID):
        result = scheduler.run_scheduled_pass()
    assert result["run_id"] > 0
    assert result["consolidation_pending"]["resolved"] >= 1
    assert database.list_consolidation_pending(device, "US01") == []
    assert len(database.list_memories(device, "US01")) == 2


def test_scheduler_pass_survives_pending_consumer_failure():
    with patch("app.scheduler.process_all_due_replies",
               side_effect=_fake_reply_result), \
            patch("app.evolution.process_consolidation_pending",
                  side_effect=RuntimeError("consumer exploded")):
        result = scheduler.run_scheduled_pass()
    assert result["run_id"] > 0
    assert result["error"] is None
    assert "consumer exploded" in \
        result["consolidation_pending"]["error"]
    assert result["consolidation_pending"]["resolved"] == 0


def test_pending_retry_reuses_validated_result_no_llm():
    """Round 3 P1-1: publish-failed job persists its validated
    result encrypted; retry re-applies THAT result — the LLM is
    not called again, so a different regeneration cannot create
    semantic duplicates."""
    device = "batch1-pending-validated-reuse"
    letter = _seed(device)

    def fake_chat(system, user, **kw):
        eligibility.set_eligibility(
            letter["id"], "letter", "pending", reason_code="under_review")
        return VALID

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "pending", out
    row = database.list_consolidation_pending(device, "US01")[0]
    assert row["validated_result"]["data"]["memories"][0]["text"] == \
        "他搬到了新城市"
    # Stored encrypted: raw column holds no plaintext memory text.
    conn = database.connect()
    try:
        enc = conn.execute(
            "SELECT validated_result_enc FROM consolidation_pending"
            " WHERE device_id = ?", (device,)).fetchone()[0]
    finally:
        conn.close()
    assert enc and "他搬到了新城市" not in enc
    assert database.is_encrypted(enc)

    eligibility.set_eligibility(letter["id"], "letter", "eligible")
    different = json.dumps({
        "memories": [{"kind": "milestone",
                      "text": "他搬去了另一座城市生活",
                      "importance": 0.8}],
        "persona_summary": "完全不同的摘要。",
    }, ensure_ascii=False)
    with patch("app.evolution.chat_complete",
               return_value=different) as mock:
        counts = evolution.process_consolidation_pending(limit=50)
    assert counts["resolved"] >= 1
    # This device's job never re-called the LLM (other queued
    # schema-failed jobs may legitimately regenerate).
    for call in mock.call_args_list:
        assert ZH_LETTER[:20] not in str(call)
    texts = sorted(m["text"]
                   for m in database.list_memories(device, "US01"))
    assert texts == ["他搬到了新城市", "他用晨跑给自己打气"]
    assert "刚搬到新城市" in database.get_persona(
        device, "US01")["summary"]
    assert database.list_consolidation_pending(device, "US01") == []


def test_validated_result_not_reused_after_source_invalidated():
    """P0 laundering guard: result distilled from [L1, L2] whose
    publish failed when L2 was invalidated mid-generation must
    NOT be re-applied against clean subset [L1] on retry — it
    is discarded and regenerated from [L1] only, so L2 content
    never lands in eligible memory/summary."""
    device = "batch1-validated-laundering"
    l1 = database.create_user_letter(
        device, "US01", "第一封信：我最近开始晨跑，状态不错。",
        "2999-01-01", False)
    l2 = database.create_user_letter(
        device, "US01", "第二封信独有标记紫藤XYZ，这是敏感内容。",
        "2999-01-01", False)
    database.update_persona(device, "US01", {
        "summary": "旧版摘要", "summary_source": "rule"})
    poisoned = json.dumps({
        "memories": [{"kind": "note",
                      "text": "紫藤XYZ敏感记忆",
                      "importance": 0.8}],
        "persona_summary": "含紫藤XYZ的摘要。",
    }, ensure_ascii=False)

    def fake_chat(system, user, **kw):
        eligibility.set_eligibility(
            l2["id"], "letter", "ineligible",
            reason_code="crisis_isolation")
        return poisoned

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "pending", out
    row = database.list_consolidation_pending(device, "US01")[0]
    assert row["validated_result_state"] == "ok"
    fp = row["validated_result"]["input_fingerprint"]
    assert sorted(fp["source_letter_ids"]) == sorted(
        [l1["id"], l2["id"]])
    assert "紫藤XYZ" not in database.get_persona(
        device, "US01")["summary"]

    clean = json.dumps({
        "memories": [{"kind": "note",
                      "text": "他开始晨跑，状态不错",
                      "importance": 0.7}],
        "persona_summary": "他开始晨跑了。",
    }, ensure_ascii=False)
    prompts = []

    def clean_chat(system, user, **kw):
        prompts.append(user)
        return clean

    with patch("app.evolution.chat_complete",
               side_effect=clean_chat) as mock:
        counts = evolution.process_consolidation_pending(limit=50)
    assert counts["resolved"] >= 1
    # Regenerated (LLM called) with L1 only: L2 text never in
    # any prompt for this job, stored result not reused.
    mine = [p for p in prompts if "第一封信" in p]
    assert mine, "expected regeneration call for this device"
    assert all("紫藤XYZ" not in p for p in mine)
    eligible_texts = [m["text"] for m in
                      eligibility.filter_eligible_memories(
                          database.list_memories(device, "US01"))]
    assert eligible_texts == ["他开始晨跑，状态不错"]
    assert "紫藤XYZ" not in database.get_persona(
        device, "US01")["summary"]
    assert database.list_consolidation_pending(device, "US01") == []


def test_pending_decrypt_failed_fails_closed_no_regeneration():
    """Stored validated result that cannot be decrypted is
    distinguished from 'no stored result': retry must NOT
    silently regenerate via LLM; it bumps attempts and stays
    visible (fail-closed)."""
    device = "batch1-pending-decrypt-failed"
    letter = _seed(device)

    def fake_chat(system, user, **kw):
        eligibility.set_eligibility(
            letter["id"], "letter", "pending",
            reason_code="under_review")
        return VALID

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "pending", out
    row = database.list_consolidation_pending(device, "US01")[0]
    assert row["validated_result_state"] == "ok"
    # Tamper with the ciphertext.
    conn = database.connect()
    try:
        conn.execute(
            "UPDATE consolidation_pending"
            " SET validated_result_enc = 'not-a-valid-token'"
            " WHERE device_id = ?", (device,))
        conn.commit()
    finally:
        conn.close()
    row = database.list_consolidation_pending(device, "US01")[0]
    assert row["validated_result"] is None
    assert row["validated_result_state"] == "decrypt_failed"
    before_attempts = row["attempts"]

    eligibility.set_eligibility(letter["id"], "letter", "eligible")
    prompts = []

    def regen_chat(system, user, **kw):
        prompts.append(user)
        return VALID

    with patch("app.evolution.chat_complete",
               side_effect=regen_chat):
        evolution.process_consolidation_pending(limit=50)
    # This device's job never regenerated.
    assert all(ZH_LETTER[:20] not in p for p in prompts)
    rows = database.list_consolidation_pending(device, "US01")
    assert len(rows) == 1
    assert rows[0]["attempts"] == before_attempts + 1
    assert "decrypt_failed" in rows[0]["error_reason"]
    assert rows[0]["validated_result_state"] == "decrypt_failed"
    assert all(not eligibility.is_eligible(m["id"], "memory")
               for m in database.list_memories(device, "US01"))


def test_pending_no_stored_result_state_none():
    """Schema-failed job has no validated result: state 'none'
    (retry may regenerate), distinct from decrypt_failed."""
    device = "batch1-pending-state-none"
    _queue_pending(device)
    row = database.list_consolidation_pending(device, "US01")[0]
    assert row["validated_result"] is None
    assert row["validated_result_state"] == "none"
