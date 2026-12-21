"""Batch 1 §1.1: crisis content-eligibility + lineage (K/L safety).

Covers:
- crisis letter / crisis template reply never enter recent-letter
  excerpts, the memory pool, or distillation input;
- lineage multi-source strictest inheritance (eligible / pending /
  ineligible / missing source), transitive contamination A->B->C;
- DAG cycle rejection, including concurrent A->B + B->A writes
  that must not jointly close a cycle;
- pending / missing / evaluation-failure fail-closed;
- publish_derived version-snapshot recheck (TOCTOU): a source
  changed or invalidated during generation rejects the publish;
- source invalidated after the fact recursively invalidates
  descendants (memories + persona_summary), and read-time checks
  exclude them even if a record is manually flipped back.
"""
import os
import tempfile
import threading
import uuid
from unittest.mock import patch

import pytest

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-test-eligibility-")
os.environ["JWT_SECRET"] = "test-secret"
for k in ("DASHSCOPE_API_KEY", "HUNYUAN_API_KEY", "SILICONFLOW_API_KEY",
          "ZHIPU_API_KEY", "GENERIC_LLM_API_KEY"):
    os.environ.pop(k, None)

from app import crisis, database, eligibility, evolution  # noqa: E402
from app.context import build_reply_context  # noqa: E402

database.init_db()

CRISIS_LETTER = "我真的撑不下去了，我想自杀，觉得活着没意思。"
CHAR = "US01"


def _dev(tag: str) -> str:
    return f"elig-{tag}-{uuid.uuid4().hex[:8]}"


def _user_letter(device_id: str, text: str) -> dict:
    return database.create_user_letter(
        device_id, CHAR, text, "2999-01-01", False)


def _node(tag: str) -> str:
    return f"{tag}-{uuid.uuid4().hex[:8]}"


# ---------- evaluation + versioning ----------

def test_evaluate_letter_records_verdict_and_versions():
    dev = _dev("eval")
    normal = _user_letter(dev, "今天在阳台给薄荷浇了水，心情不错。")
    record = eligibility.evaluate_letter(normal)
    assert record["eligibility"] == "eligible"
    assert record["risk_class"] == "none"
    assert record["policy_version"] == eligibility.POLICY_VERSION
    assert record["eligibility_version"] == 1
    # Re-evaluation with no change does not bump the version
    # (publish snapshots must survive ordinary context assembly).
    assert eligibility.evaluate_letter(normal)["eligibility_version"] == 1
    assert eligibility.is_eligible(normal["id"], "letter") is True

    crisis_letter = _user_letter(dev, CRISIS_LETTER)
    record = eligibility.evaluate_letter(crisis_letter)
    assert record["eligibility"] == "ineligible"
    assert record["risk_class"] == "crisis"
    assert record["reason_code"] == "crisis_detected"
    assert eligibility.is_eligible(crisis_letter["id"], "letter") is False


def test_evaluation_never_loosens_manual_state():
    dev = _dev("manual")
    letter = _user_letter(dev, "聊聊最近读的一本书，讲的是山里的生活。")
    eligibility.evaluate_letter(letter)
    record = eligibility.set_eligibility(
        letter["id"], "letter", "pending", reason_code="under_review")
    assert record["eligibility_version"] == 2
    # Clean re-evaluation must not override the manual pending.
    record = eligibility.evaluate_letter(letter)
    assert record["eligibility"] == "pending"
    assert record["eligibility_version"] == 2
    assert eligibility.is_eligible(letter["id"], "letter") is False
    # Explicit restore bumps again.
    record = eligibility.set_eligibility(letter["id"], "letter", "eligible")
    assert record["eligibility_version"] == 3
    assert eligibility.is_eligible(letter["id"], "letter") is True


def test_missing_and_pending_fail_closed():
    assert eligibility.is_eligible(_node("never-seen"), "letter") is False
    assert eligibility.get_eligibility(_node("never-seen"), "letter") is None
    # Derived object with no recorded sources cannot publish.
    derived = _node("orphan")
    assert eligibility.derived_eligibility(derived, "memory") == "pending"
    assert eligibility.publish_derived(derived, "memory", {}) is False
    assert eligibility.is_eligible(derived, "memory") is False
    assert eligibility.get_eligibility(
        derived, "memory")["eligibility"] == "pending"


# ---------- context wiring ----------

def test_crisis_letter_and_template_never_enter_context_excerpts():
    dev = _dev("ctx-crisis")
    _user_letter(dev, "第一封普通信，聊聊阳台的薄荷长势。")
    _user_letter(dev, CRISIS_LETTER)
    database.create_reply_letter(dev, CHAR, crisis.crisis_reply_text("Maggie"))
    _user_letter(dev, "后来一封普通信，聊聊周末去爬山。")
    ctx = build_reply_context(dev, CHAR)
    assert "薄荷长势" in ctx
    assert "周末去爬山" in ctx
    assert "想自杀" not in ctx
    assert "撑不下去" not in ctx
    assert "12356" not in ctx  # crisis template hotline stays out


def test_pending_letter_excluded_from_recent_six_with_backfill():
    dev = _dev("ctx-pending")
    letters = [
        _user_letter(dev, f"这是第{i}封普通信，标记薄荷{i}号。")
        for i in range(7)
    ]
    eligibility.evaluate_letter(letters[-1])
    eligibility.set_eligibility(
        letters[-1]["id"], "letter", "pending", reason_code="under_review")
    ctx = build_reply_context(dev, CHAR)
    assert "薄荷6号" not in ctx  # pending latest letter excluded
    assert "薄荷0号" in ctx  # older eligible letter backfills the six
    assert "薄荷5号" in ctx


def test_memory_pool_excludes_crisis_and_contaminated_memories():
    dev = _dev("ctx-memory")
    crisis_letter = _user_letter(dev, CRISIS_LETTER)
    eligibility.evaluate_letter(crisis_letter)
    clean = database.create_memory(
        dev, CHAR, "note", "他喜欢在阳台种薄荷", importance=0.9)
    database.create_memory(
        dev, CHAR, "note", "他曾经说想自杀，觉得活着没意思", importance=0.99)
    # Clean text, but derived from the crisis letter: lineage
    # contamination must exclude it even though the text is benign.
    contaminated = database.create_memory(
        dev, CHAR, "note", "他最近情绪经历了很大的波动", importance=0.95)
    eligibility.add_lineage_edge(
        contaminated["id"], "memory", crisis_letter["id"], "letter")
    ctx = build_reply_context(dev, CHAR, query_text="薄荷")
    assert "阳台种薄荷" in ctx
    assert "想自杀" not in ctx
    assert "情绪经历了很大的波动" not in ctx
    assert eligibility.is_eligible(clean["id"], "memory") is True
    assert eligibility.is_eligible(contaminated["id"], "memory") is False


def test_evaluation_failure_excludes_letter_fail_closed(monkeypatch):
    dev = _dev("ctx-fail")
    _user_letter(dev, "一封正常的信，聊聊阳台的薄荷。")
    _user_letter(dev, "另一封信，带着故障标记需要判定。")
    real_detect = crisis.detect_crisis

    def flaky(text):
        if "故障标记" in text:
            raise RuntimeError("detector unavailable")
        return real_detect(text)

    monkeypatch.setattr(crisis, "detect_crisis", flaky)
    ctx = build_reply_context(dev, CHAR)
    assert "阳台的薄荷" in ctx
    assert "故障标记" not in ctx


# ---------- lineage inheritance ----------

def test_lineage_multi_source_strictest_inheritance():
    dev = _dev("multi")
    l1 = _user_letter(dev, "第一封来源信，聊聊工作。")
    l2 = _user_letter(dev, "第二封来源信，聊聊家人。")
    eligibility.evaluate_letter(l1)
    eligibility.evaluate_letter(l2)
    derived = _node("derived")
    eligibility.add_lineage_edge(derived, "memory", l1["id"], "letter")
    eligibility.add_lineage_edge(derived, "memory", l2["id"], "letter")
    # Duplicate edge is idempotent.
    assert eligibility.add_lineage_edge(
        derived, "memory", l1["id"], "letter") is False
    assert eligibility.derived_eligibility(derived, "memory") == "eligible"

    # One pending source -> derived pending, publish rejected.
    eligibility.set_eligibility(l2["id"], "letter", "pending")
    assert eligibility.derived_eligibility(derived, "memory") == "pending"
    snapshot = eligibility.snapshot_versions(
        [(l1["id"], "letter"), (l2["id"], "letter")])
    assert eligibility.publish_derived(derived, "memory", snapshot) is False
    assert eligibility.is_eligible(derived, "memory") is False

    # Source restored + fresh snapshot -> publish succeeds.
    eligibility.set_eligibility(l2["id"], "letter", "eligible")
    snapshot = eligibility.snapshot_versions(
        [(l1["id"], "letter"), (l2["id"], "letter")])
    assert eligibility.publish_derived(derived, "memory", snapshot) is True
    assert eligibility.is_eligible(derived, "memory") is True
    # Re-publishing is a new generation: the derived object's own
    # version bumps so downstream snapshots cannot stay valid.
    version = eligibility.get_eligibility(
        derived, "memory")["eligibility_version"]
    assert eligibility.publish_derived(derived, "memory", snapshot) is True
    assert eligibility.get_eligibility(
        derived, "memory")["eligibility_version"] == version + 1

    # One ineligible source -> derived ineligible, recursively.
    eligibility.set_eligibility(l1["id"], "letter", "ineligible")
    assert eligibility.derived_eligibility(derived, "memory") == "ineligible"
    assert eligibility.is_eligible(derived, "memory") is False
    assert eligibility.get_eligibility(
        derived, "memory")["eligibility"] == "ineligible"


def test_transitive_contamination_a_b_c():
    dev = _dev("transitive")
    letter = _user_letter(dev, "来源信，聊聊最近的计划。")
    eligibility.evaluate_letter(letter)
    b = _node("b")
    c = _node("c")
    eligibility.add_lineage_edge(b, "memory", letter["id"], "letter")
    assert eligibility.publish_derived(
        b, "memory",
        eligibility.snapshot_versions([(letter["id"], "letter")])) is True
    eligibility.add_lineage_edge(c, "persona_summary", b, "memory")
    assert eligibility.publish_derived(
        c, "persona_summary",
        eligibility.snapshot_versions([(b, "memory")])) is True
    assert eligibility.is_eligible(c, "persona_summary") is True

    # Source invalidated afterwards: B and C both fall.
    changed = eligibility.invalidate_descendants(letter["id"], "letter")
    # invalidate_descendants alone does not touch the source, but
    # descendants are set ineligible regardless.
    assert (b, "memory") in changed
    assert (c, "persona_summary") in changed
    assert eligibility.is_eligible(b, "memory") is False
    assert eligibility.is_eligible(c, "persona_summary") is False

    # Invalidate the source itself, then manually flip B's own
    # record back to eligible: read-time inheritance must still
    # exclude B (and C) — downstream reads never rely solely on
    # the descendant cascade having run.
    eligibility.set_eligibility(letter["id"], "letter", "ineligible")
    eligibility.set_eligibility(b, "memory", "eligible")
    assert eligibility.derived_eligibility(b, "memory") == "ineligible"
    assert eligibility.is_eligible(b, "memory") is False
    assert eligibility.is_eligible(c, "persona_summary") is False


def test_lineage_cycle_rejected_sequentially():
    a, b, c = _node("a"), _node("b"), _node("c")
    assert eligibility.add_lineage_edge(a, "memory", b, "memory") is True
    assert eligibility.add_lineage_edge(b, "memory", c, "memory") is True
    with pytest.raises(eligibility.LineageCycleError):
        eligibility.add_lineage_edge(c, "memory", a, "memory")
    with pytest.raises(eligibility.LineageCycleError):
        eligibility.add_lineage_edge(a, "memory", a, "memory")
    # The rejected edges were not written.
    assert eligibility.lineage_sources(c, "memory") == []


def test_lineage_concurrent_opposite_edges_cannot_close_cycle():
    a, b = _node("conc-a"), _node("conc-b")
    barrier = threading.Barrier(2)
    results: list = []

    def writer(derived, source):
        barrier.wait(timeout=10)
        try:
            results.append(
                ("ok", eligibility.add_lineage_edge(
                    derived, "memory", source, "memory")))
        except Exception as exc:  # noqa: BLE001 - asserted below
            results.append(("error", type(exc).__name__))

    threads = [threading.Thread(target=writer, args=(a, b)),
               threading.Thread(target=writer, args=(b, a))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(kind for kind, _ in results) == ["error", "ok"]
    # Exactly one direction exists; no cycle was formed.
    edges = (eligibility.lineage_sources(a, "memory")
             + eligibility.lineage_sources(b, "memory"))
    assert len(edges) == 1


# ---------- publish protocol / TOCTOU ----------

def test_publish_rejected_when_source_version_changes():
    dev = _dev("toctou")
    letter = _user_letter(dev, "生成期间来源信，聊聊旅行。")
    eligibility.evaluate_letter(letter)
    derived = _node("gen")
    eligibility.add_lineage_edge(derived, "memory", letter["id"], "letter")
    snapshot = eligibility.snapshot_versions([(letter["id"], "letter")])
    # Source re-determined (still eligible) during generation:
    # version moved, stale snapshot must not publish.
    eligibility.set_eligibility(letter["id"], "letter", "eligible")
    assert eligibility.publish_derived(derived, "memory", snapshot) is False
    assert eligibility.is_eligible(derived, "memory") is False
    assert eligibility.get_eligibility(
        derived, "memory")["eligibility"] == "pending"
    # Fresh snapshot publishes.
    fresh = eligibility.snapshot_versions([(letter["id"], "letter")])
    assert eligibility.publish_derived(derived, "memory", fresh) is True
    assert eligibility.is_eligible(derived, "memory") is True


def test_publish_rejected_when_snapshot_missing_source():
    dev = _dev("snap-missing")
    letter = _user_letter(dev, "来源信，聊聊读书。")
    eligibility.evaluate_letter(letter)
    derived = _node("gen2")
    eligibility.add_lineage_edge(derived, "memory", letter["id"], "letter")
    assert eligibility.publish_derived(derived, "memory", {}) is False
    assert eligibility.is_eligible(derived, "memory") is False


# ---------- evolution wiring ----------

def _fake_consolidation_payload():
    return ('{"memories": [{"kind": "note", "text": "他喜欢在阳台种薄荷",'
            ' "emotion": "开心", "importance": 0.8}],'
            ' "persona_summary": "我是Maggie，我们聊过阳台的薄荷，慢慢熟悉起来。"}')


def test_consolidation_excludes_crisis_and_records_lineage():
    dev = _dev("evo")
    normal = _user_letter(dev, "最近在阳台种了薄荷，长得很好，心情也不错。")
    crisis_letter = _user_letter(dev, CRISIS_LETTER)
    captured = {}

    def fake_chat(system, user, **kw):
        captured["user"] = user
        return _fake_consolidation_payload()

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(dev, CHAR, force=True)
    assert out["status"] == "done", out
    assert "想自杀" not in captured["user"]
    assert "薄荷" in captured["user"]

    memories = database.list_memories(dev, CHAR)
    assert len(memories) == 1
    memory = memories[0]
    # Lineage: derived=memory, source=the eligible letter only.
    assert eligibility.lineage_sources(memory["id"], "memory") == [
        (str(normal["id"]), "letter")]
    assert eligibility.is_eligible(memory["id"], "memory") is True
    assert eligibility.is_eligible(crisis_letter["id"], "letter") is False

    summary_id = eligibility.persona_summary_id(dev, CHAR)
    assert eligibility.lineage_sources(summary_id, "persona_summary") == [
        (str(normal["id"]), "letter")]
    assert eligibility.is_eligible(summary_id, "persona_summary") is True
    persona = database.get_persona(dev, CHAR)
    assert "薄荷" in persona["summary"]
    ctx = build_reply_context(dev, CHAR, query_text="薄荷")
    assert "阳台种薄荷" in ctx
    assert "想自杀" not in ctx


def test_source_invalidated_after_consolidation_cascades_to_context():
    dev = _dev("evo-invalidate")
    normal = _user_letter(dev, "最近在阳台种了薄荷，长得很好，心情也不错。")
    with patch("app.evolution.chat_complete",
               return_value=_fake_consolidation_payload()):
        out = evolution.run_consolidation(dev, CHAR, force=True)
    assert out["status"] == "done", out
    memory = database.list_memories(dev, CHAR)[0]
    summary_id = eligibility.persona_summary_id(dev, CHAR)
    assert eligibility.is_eligible(memory["id"], "memory") is True
    assert eligibility.is_eligible(summary_id, "persona_summary") is True

    # The source letter is later judged ineligible: memory and
    # summary must fall recursively and leave ordinary context.
    eligibility.set_eligibility(
        normal["id"], "letter", "ineligible",
        reason_code="reclassified")
    assert eligibility.get_eligibility(
        memory["id"], "memory")["eligibility"] == "ineligible"
    assert eligibility.get_eligibility(
        summary_id, "persona_summary")["eligibility"] == "ineligible"
    ctx = build_reply_context(dev, CHAR, query_text="薄荷")
    assert "阳台种薄荷" not in ctx
    assert "慢慢熟悉起来" not in ctx


def test_source_invalidated_during_generation_rejects_publish():
    dev = _dev("evo-toctou")
    normal = _user_letter(dev, "最近在阳台种了薄荷，长得很好，心情也不错。")

    def fake_chat(system, user, **kw):
        # Source is invalidated while the LLM is generating.
        eligibility.set_eligibility(
            normal["id"], "letter", "ineligible",
            reason_code="reclassified")
        return _fake_consolidation_payload()

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(dev, CHAR, force=True)
    assert out["status"] == "done", out
    # Memory row exists but was never published; summary not written.
    memories = database.list_memories(dev, CHAR)
    assert len(memories) == 1
    assert eligibility.is_eligible(memories[0]["id"], "memory") is False
    persona = database.get_persona(dev, CHAR)
    assert "慢慢熟悉起来" not in (persona["summary"] or "")
    ctx = build_reply_context(dev, CHAR, query_text="薄荷")
    assert "阳台种薄荷" not in ctx


def test_pending_letter_never_enters_distillation():
    dev = _dev("evo-pending")
    normal = _user_letter(dev, "最近在阳台种了薄荷，长得很好。")
    pending = _user_letter(dev, "这封信带着待审标记，聊聊秘密花园。")
    eligibility.evaluate_letter(pending)
    eligibility.set_eligibility(
        pending["id"], "letter", "pending", reason_code="under_review")
    captured = {}

    def fake_chat(system, user, **kw):
        captured["user"] = user
        return _fake_consolidation_payload()

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out = evolution.run_consolidation(dev, CHAR, force=True)
    assert out["status"] == "done", out
    assert "待审标记" not in captured["user"]
    assert "秘密花园" not in captured["user"]
    memory = database.list_memories(dev, CHAR)[0]
    assert eligibility.lineage_sources(memory["id"], "memory") == [
        (str(normal["id"]), "letter")]
