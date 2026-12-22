"""Batch 2: 去截断提炼 + 冲突仲裁 + 纠正 proposal (定稿
§2.3/§3.1/§3.3) and the controlled-enum schema extension."""
import json
import os
import tempfile
from unittest.mock import patch

import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-b2c-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import (consolidation_schema as schema, database,  # noqa: E402
                 eligibility, evolution)

database.init_db()


def _payload(memories, summary="我是他的笔友。", corrections=None):
    data = {"memories": memories, "persona_summary": summary}
    if corrections is not None:
        data["corrections"] = corrections
    return json.dumps(data, ensure_ascii=False)


# ---- schema extension, backward compatible ----

def test_schema_v1_payload_unchanged_shape():
    data = schema.parse_and_validate(_payload(
        [{"kind": "note", "text": "他喜欢薄荷", "importance": 0.7}]))
    assert data == {
        "memories": [{"kind": "note", "text": "他喜欢薄荷",
                      "emotion": None, "importance": 0.7}],
        "persona_summary": "我是他的笔友。"}


def test_schema_controlled_enums_rejected_when_invented():
    for field, value in (("entity", "user.mom"),
                         ("fact_key", "address"),
                         ("confidence", "certain"),
                         ("update_reason", "changed_mind"),
                         ("time_precision", "soon")):
        with pytest.raises(schema.ConsolidationSchemaError):
            schema.parse_and_validate(_payload(
                [{"kind": "note", "text": "x", field: value}]))
    ok = schema.parse_and_validate(_payload(
        [{"kind": "profile", "text": "他搬到了吉隆坡",
          "entity": "user", "fact_key": "primary_residence",
          "confidence": "high", "update_reason": "new_period",
          "valid_from": "2026-11-01", "time_precision": "day"}],
        corrections=[{"target_memory_id": 3, "text": "纠正后的事实",
                      "correction_type": "correction"}]))
    assert ok["memories"][0]["fact_key"] == "primary_residence"
    assert ok["corrections"][0]["target_memory_id"] == 3


def test_schema_correction_requires_positive_target():
    with pytest.raises(schema.ConsolidationSchemaError):
        schema.parse_and_validate(_payload(
            [], corrections=[{"target_memory_id": "3", "text": "x"}]))


# ---- 去截断: whole letter into distillation ----

def test_events_since_whole_letter():
    device = "b2-whole-letter"
    tail = "尾部关键事实：他下个月要去槟城开新厂。"
    text = "前段日常。" * 200 + tail  # >1000 chars, tail beyond 300
    database.create_user_letter(device, "US01", text, "2999-01-01", False)
    events = database.events_since(device, "US01", None)
    assert events["letters"][0]["text"] == text
    assert tail in events["letters"][0]["text"]


def test_long_letter_tail_fact_distilled():
    device = "b2-long-tail"
    tail_marker = "紫藤尾部标记XYZ"
    text = ("这周工作很忙，车间排产紧。" * 80
            + f"最后说一件大事：{tail_marker}，他决定下个月搬去槟城。")
    assert len(text) > 900
    database.create_user_letter(device, "US01", text, "2999-01-01", False)
    database.update_persona(device, "US01", {
        "summary": "旧版摘要", "summary_source": "rule"})
    prompts = []

    def fake_chat(system, user, **kw):
        prompts.append(user)
        return _payload([{
            "kind": "milestone", "text": "他决定下个月搬去槟城",
            "importance": 0.9, "entity": "user",
            "fact_key": "primary_residence", "confidence": "high",
            "update_reason": "new_period",
            "valid_from": "2027-01-01", "time_precision": "month"}])

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "done", out
    assert prompts and tail_marker in prompts[0]
    memories = database.list_memories(device, "US01")
    assert any("槟城" in m["text"] for m in memories)
    moved = [m for m in memories if "槟城" in m["text"]][0]
    assert moved["fact_key"] == "primary_residence"
    assert moved["confidence"] == "high"
    # Evidence bound to the user letter.
    with database.connect() as conn:
        sources = conn.execute(
            "SELECT evidence_type FROM memory_sources"
            " WHERE memory_id = ?", (moved["id"],)).fetchall()
    assert [r[0] for r in sources] == ["direct"]


def test_multi_letter_prompt_segmented_per_letter():
    device = "b2-segments"
    database.create_user_letter(
        device, "US01", "第一封：我开始晨跑了。", "2999-01-01", False)
    database.create_user_letter(
        device, "US01", "第二封：我养了一只猫。", "2999-01-01", False)
    database.update_persona(device, "US01", {
        "summary": "旧版摘要", "summary_source": "rule"})
    prompts = []

    def fake_chat(system, user, **kw):
        prompts.append(user)
        return _payload([{"kind": "note", "text": "他开始晨跑",
                          "importance": 0.6}])

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        evolution.run_consolidation(device, "US01", force=True)
    assert "第 1 封" in prompts[0] and "第 2 封" in prompts[0]
    assert "第一封：我开始晨跑了。" in prompts[0]
    assert "第二封：我养了一只猫。" in prompts[0]


def test_crisis_letter_still_excluded_from_distillation():
    device = "b2-crisis-excluded"
    database.create_user_letter(
        device, "US01", "我真的撑不下去了，我想自杀，觉得活着没意思。"
        + "补充很多日常内容。" * 60, "2999-01-01", False)
    database.update_persona(device, "US01", {
        "summary": "旧版摘要", "summary_source": "rule"})
    prompts = []

    def fake_chat(system, user, **kw):
        prompts.append(user)
        return _payload([])

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        evolution.run_consolidation(device, "US01", force=True)
    assert all("想自杀" not in p for p in prompts)


# ---- conflict arbitration ----

def _seed_slot(device):
    return database.create_memory(
        device, "US01", "profile", "他住在新加坡", importance=0.9,
        entity="user", fact_key="primary_residence",
        confidence="high")


def test_single_value_slot_supersede_with_time():
    device = "b2-slot-supersede"
    old = _seed_slot(device)
    eligibility.evaluate_text(old["id"], "memory", old["text"])
    applied = evolution._apply_llm_consolidation(
        device, "US01",
        {"memories": [{
            "kind": "profile", "text": "他住在吉隆坡", "emotion": None,
            "importance": 0.9, "entity": "user",
            "fact_key": "primary_residence", "confidence": "high",
            "update_reason": "new_period",
            "valid_from": "2026-11-01"}],
         "persona_summary": ""})
    assert applied["superseded"] == 1
    current = database.list_memories(device, "US01")
    assert [m["text"] for m in current] == ["他住在吉隆坡"]
    assert database.get_memory(old["id"])["status"] == "superseded"


def test_single_value_unknown_reason_disputed_not_supersede():
    device = "b2-slot-unknown"
    old = _seed_slot(device)
    applied = evolution._apply_llm_consolidation(
        device, "US01",
        {"memories": [{
            "kind": "profile", "text": "他住在曼谷", "emotion": None,
            "importance": 0.9, "entity": "user",
            "fact_key": "primary_residence", "confidence": "medium",
            "update_reason": "unknown"}],
         "persona_summary": ""})
    assert applied["superseded"] == 0
    assert database.get_memory(old["id"])["status"] == "active"
    disputed = [m for m in database.list_memories(device, "US01")
                if m["text"] == "他住在曼谷"]
    assert disputed and disputed[0]["status"] == "disputed"


def test_multi_value_never_auto_overwrites():
    device = "b2-multi-pet"
    database.create_memory(
        device, "US01", "note", "咪咪三岁", entity="user",
        fact_key="pet", subject_label="咪咪")
    applied = evolution._apply_llm_consolidation(
        device, "US01",
        {"memories": [{
            "kind": "note", "text": "大黄五岁", "emotion": None,
            "importance": 0.7, "entity": "user", "fact_key": "pet",
            "subject_label": "大黄", "confidence": "high",
            "update_reason": "new_period",
            "valid_from": "2026-11-01"}],
         "persona_summary": ""})
    assert applied["superseded"] == 0
    texts = {m["text"] for m in database.list_memories(device, "US01")}
    assert texts == {"咪咪三岁", "大黄五岁"}


# ---- correction proposals ----

def test_correction_proposal_applied_with_log():
    device = "b2-correction-ok"
    memory = database.create_memory(
        device, "US01", "profile", "他在新加坡工作", importance=0.9,
        entity="user", fact_key="work_location", confidence="medium")
    letter = database.create_user_letter(
        device, "US01", "纠正一下，我不在新加坡工作，我在吉隆坡。",
        "2999-01-01", False)
    outcome = database.apply_correction_proposals(
        device, "US01",
        [{"target_memory_id": memory["id"],
          "text": "他在吉隆坡工作", "correction_type": "correction"}],
        trigger_letter_ids=[letter["id"]],
        expected_revisions={
            memory["id"]: memory["current_revision_id"]})
    assert outcome["applied"] == 1 and outcome["pending"] == 0
    assert outcome["publish_failed"] == 0
    current = database.get_memory(memory["id"])
    assert current["text"] == "他在吉隆坡工作"
    assert current["confidence"] == "high"
    assert current["revision_no"] == 2
    revisions = database.list_memory_revisions(memory["id"])
    assert revisions[0]["text"] == "他在新加坡工作"
    assert revisions[1]["change_reason"] == "correction"
    with database.connect() as conn:
        log = conn.execute(
            "SELECT result, new_revision_id FROM correction_log"
            " WHERE device_id = ?", (device,)).fetchall()
        evidence = conn.execute(
            "SELECT evidence_type FROM memory_sources"
            " WHERE revision_id = ?",
            (current["current_revision_id"],)).fetchall()
    assert [r[0] for r in log] == ["applied"]
    assert [r[0] for r in evidence] == ["correction"]


def test_correction_foreign_target_pending():
    device = "b2-correction-foreign"
    foreign = database.create_memory(
        "b2-other-device", "US01", "note", "别人的记忆")
    outcome = database.apply_correction_proposals(
        device, "US01",
        [{"target_memory_id": foreign["id"], "text": "改掉它",
          "correction_type": "correction"},
         {"target_memory_id": 999999, "text": "不存在的",
          "correction_type": "correction"}])
    assert outcome["applied"] == 0 and outcome["pending"] == 2
    assert outcome["publish_failed"] == 0
    assert database.get_memory(foreign["id"])["text"] == "别人的记忆"
    with database.connect() as conn:
        results = [r[0] for r in conn.execute(
            "SELECT result FROM correction_log WHERE device_id = ?"
            " ORDER BY correction_id", (device,)).fetchall()]
    assert results == ["correction_pending", "correction_pending"]


def test_correction_cas_mismatch_disputed():
    device = "b2-correction-cas"
    memory = database.create_memory(device, "US01", "note", "原事实")
    database.update_memory(memory["id"], {"text": "已被别人改过"})
    outcome = database.apply_correction_proposals(
        device, "US01",
        [{"target_memory_id": memory["id"], "text": "基于旧版的纠正",
          "correction_type": "correction"}],
        expected_revisions={
            memory["id"]: memory["current_revision_id"]})
    assert outcome["applied"] == 0 and outcome["pending"] == 1
    assert outcome["publish_failed"] == 0
    assert database.get_memory(memory["id"])["text"] == "已被别人改过"
    with database.connect() as conn:
        result = conn.execute(
            "SELECT result FROM correction_log WHERE device_id = ?",
            (device,)).fetchone()[0]
    assert result == "disputed"


def test_correction_via_consolidation_end_to_end():
    device = "b2-correction-e2e"
    memory = database.create_memory(
        device, "US01", "profile", "他住在新加坡", importance=0.9,
        entity="user", fact_key="primary_residence")
    eligibility.evaluate_text(memory["id"], "memory", memory["text"])
    database.create_user_letter(
        device, "US01", "纠正一下，我已经搬到吉隆坡了，不在新加坡。",
        "2999-01-01", False)
    database.update_persona(device, "US01", {
        "summary": "旧版摘要", "summary_source": "rule"})

    def fake_chat(system, user, **kw):
        assert f"[#{memory['id']}]" in user
        return _payload([], corrections=[{
            "target_memory_id": memory["id"],
            "text": "他住在吉隆坡", "correction_type": "correction",
            "valid_from": "2026-12-01"}])

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(device, "US01", force=True)
    assert out["status"] == "done", out
    current = database.get_memory(memory["id"])
    assert current["text"] == "他住在吉隆坡"
    assert current["confidence"] == "high"
