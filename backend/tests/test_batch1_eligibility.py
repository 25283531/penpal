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


def _user_letter(device_id: str, text: str,
                 status: str = "replied") -> dict:
    return database.create_user_letter(
        device_id, CHAR, text, "2999-01-01", False, status=status)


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

    crisis_letter = _user_letter(dev, CRISIS_LETTER, status="in_transit")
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
    crisis_letter = _user_letter(dev, CRISIS_LETTER, status="in_transit")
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
    crisis_letter = _user_letter(dev, CRISIS_LETTER, status="in_transit")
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
    # Publish rejected -> pending queue, NOT applied (P1-1).
    assert out["status"] == "pending", out
    assert database.get_consolidation_applied(
        out["idempotency_key"]) is None
    assert len(database.list_consolidation_pending(dev, CHAR)) == 1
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


# ---------- review round 1 fixes (2 P0 / 3 P1 / 1 P2) ----------

def test_commit_lineage_failure_preserves_old_summary():
    """P0-1: failed atomic publish must not strip/tighten the
    still-live old summary's edges or record."""
    dev = _dev("atomic")
    l1 = _user_letter(dev, "第一封信，聊聊阳台的薄荷。")
    eligibility.evaluate_letter(l1)
    summary_id = eligibility.persona_summary_id(dev, CHAR)
    snap = eligibility.snapshot_versions([(l1["id"], "letter")])
    assert eligibility.commit_lineage_and_publish(
        summary_id, "persona_summary", [(l1["id"], "letter")], snap,
        replace=True) is True
    old_version = eligibility.get_eligibility(
        summary_id, "persona_summary")["eligibility_version"]
    # New source goes pending during generation; snapshot stale.
    l2 = _user_letter(dev, "第二封信，聊聊周末爬山。")
    eligibility.evaluate_letter(l2)
    snap2 = eligibility.snapshot_versions(
        [(l1["id"], "letter"), (l2["id"], "letter")])
    eligibility.set_eligibility(l2["id"], "letter", "pending")
    assert eligibility.commit_lineage_and_publish(
        summary_id, "persona_summary",
        [(l1["id"], "letter"), (l2["id"], "letter")], snap2,
        replace=True) is False
    # Old edges + record untouched, still eligible.
    assert eligibility.lineage_sources(summary_id, "persona_summary") == [
        (str(l1["id"]), "letter")]
    record = eligibility.get_eligibility(summary_id, "persona_summary")
    assert record["eligibility"] == "eligible"
    assert record["eligibility_version"] == old_version
    assert eligibility.is_eligible(summary_id, "persona_summary") is True


def test_consolidation_lineage_includes_input_memories():
    """P0-2: memories fed into the prompt are lineage sources of
    everything distilled, so invalidating one cascades."""
    dev = _dev("mem-lineage")
    seed = database.create_memory(
        dev, CHAR, "note", "他养了一只叫豆包的橘猫", importance=0.9)
    eligibility.evaluate_text(seed["id"], "memory", seed["text"])
    _user_letter(dev, "豆包最近胖了，抱起来沉甸甸的。")
    with patch("app.evolution.chat_complete",
               return_value=_fake_consolidation_payload()):
        out = evolution.run_consolidation(dev, CHAR, force=True)
    assert out["status"] == "done", out
    new = [m for m in database.list_memories(dev, CHAR)
           if m["id"] != seed["id"]]
    assert len(new) == 1
    sources = eligibility.lineage_sources(new[0]["id"], "memory")
    assert (str(seed["id"]), "memory") in sources
    summary_id = eligibility.persona_summary_id(dev, CHAR)
    assert (str(seed["id"]), "memory") in eligibility.lineage_sources(
        summary_id, "persona_summary")
    eligibility.set_eligibility(seed["id"], "memory", "ineligible")
    assert eligibility.is_eligible(new[0]["id"], "memory") is False
    assert eligibility.is_eligible(summary_id, "persona_summary") is False


def test_crisis_delivery_marks_ineligible_with_lineage():
    """P0-2: crisis entry point marks letter + template reply."""
    from app import replies as replies_mod
    dev = _dev("crisis-mark")
    letter = _user_letter(dev, CRISIS_LETTER, status="in_transit")
    reply = replies_mod.deliver_crisis_reply(dev, letter, "Maggie")
    assert reply is not None
    assert eligibility.get_eligibility(
        letter["id"], "letter")["eligibility"] == "ineligible"
    assert eligibility.get_eligibility(
        reply["id"], "letter")["eligibility"] == "ineligible"
    assert eligibility.lineage_sources(reply["id"], "letter") == [
        (str(letter["id"]), "letter")]
    assert eligibility.is_eligible(reply["id"], "letter") is False


def test_consolidation_temperature_and_json_mode():
    """P1-3: structured extraction runs cold with JSON mode."""
    dev = _dev("temp")
    _user_letter(dev, "最近在阳台种了薄荷，长得很好。")
    seen = {}

    def fake_chat(system, user, **kw):
        seen.update(kw)
        return _fake_consolidation_payload()

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        evolution.run_consolidation(dev, CHAR, force=True)
    assert seen["temperature"] <= 0.2
    assert seen["json_mode"] is True


def test_filter_steady_state_does_not_take_write_lock():
    """P2: already-evaluated letters filter under a held write lock
    (read-only path); a write-lock path would block/fail."""
    dev = _dev("readfirst")
    letter = _user_letter(dev, "一封普通的信，聊聊阳台的薄荷。")
    eligibility.evaluate_letter(letter)
    blocker = database.connect()
    blocker.isolation_level = None
    try:
        blocker.execute("BEGIN IMMEDIATE")
        blocker.execute(
            "UPDATE content_eligibility SET evaluated_at = evaluated_at"
            " WHERE source_id = ?", (str(letter["id"]),))
        kept = eligibility.filter_eligible_letters([letter])
        assert [lt["id"] for lt in kept] == [letter["id"]]
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


def test_derived_creation_pending_atomic_crash_injection():
    """Round 2: row + pending record are one transaction; a crash
    between creation and publish leaves the memory fail-closed —
    lazy text evaluation must not resurrect it."""
    dev = _dev("crash-pending")
    created = database.create_memory(
        dev, CHAR, "note", "他喜欢在阳台种薄荷", importance=0.9,
        eligibility_pending=True)
    record = eligibility.get_eligibility(created["id"], "memory")
    assert record["eligibility"] == "pending"
    # Simulated crash point: publish never happens.
    assert eligibility.is_eligible(created["id"], "memory") is False
    ctx = build_reply_context(dev, CHAR, query_text="薄荷")
    assert "阳台种薄荷" not in ctx
    # Consolidation crash injection: commit raises mid-apply.
    dev2 = _dev("crash-commit")
    _user_letter(dev2, "最近在阳台种了薄荷，长得很好。")
    with patch("app.evolution.chat_complete",
               return_value=_fake_consolidation_payload()), \
            patch("app.eligibility.commit_lineage_and_publish",
                  side_effect=RuntimeError("simulated crash")):
        out = evolution.run_consolidation(dev2, CHAR, force=True)
    assert out["status"] == "error", out
    memories = database.list_memories(dev2, CHAR)
    assert len(memories) == 1
    assert eligibility.get_eligibility(
        memories[0]["id"], "memory")["eligibility"] == "pending"
    assert eligibility.is_eligible(memories[0]["id"], "memory") is False
    assert "阳台种薄荷" not in build_reply_context(
        dev2, CHAR, query_text="薄荷")


def test_importance_zero_is_not_missing():
    """Round 2: importance=0 must not become the 0.6 default."""
    dev = _dev("imp0")
    out = evolution._apply_llm_consolidation(dev, CHAR, {
        "memories": [{"kind": "note", "text": "他随口提过喜欢雨天",
                      "importance": 0}],
        "persona_summary": ""})
    assert out["added"] == 1
    memory = database.list_memories(dev, CHAR)[0]
    assert memory["importance"] == 0.1  # storage floor, not 0.6


def test_member_choice_quota_atomic_and_remaining():
    """Round 2: concurrent choice opens cannot exceed 3/30d;
    remaining is exact; re-grant consumes nothing."""
    dev = _dev("quota")
    chars = ["UK02", "UK03", "CA02", "CA03", "AU02", "AU03"]
    results: list = []
    barrier = threading.Barrier(len(chars))

    def opener(cid):
        barrier.wait(timeout=10)
        results.append(database.grant_member_choice_unlock(dev, cid))

    threads = [threading.Thread(target=opener, args=(c,))
               for c in chars]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    granted = [r for r in results if r is not None]
    assert len(granted) == 3, results
    assert sorted(granted) == [0, 1, 2]
    assert database.member_choice_remaining(dev) == 0
    assert database.member_choice_opens_last_30d(dev) == 3
    # Already-granted character: no extra quota consumed.
    opened = [c for c in chars
              if c in database.unlock_sources(dev)]
    assert database.grant_member_choice_unlock(dev, opened[0]) == 0
    assert database.member_choice_opens_last_30d(dev) == 3


def test_member_choice_30d_boundary_uses_real_timestamps():
    """Round 2 C: the rolling-30-day window compares real
    timestamps (julianday), not ISO strings — a choice open
    30 days + 5 minutes ago is outside the window even though
    its 'T'-separated ISO string sorts after the space-separated
    datetime('now', '-30 days') cutoff on the boundary date.
    Both the remaining-quota read and the atomic grant use the
    same boundary."""
    def seed(dev, modifiers, cids):
        with database.connect() as conn:
            for cid in cids:
                conn.execute(
                    "INSERT INTO unlocks (device_id, character_id,"
                    " source, created_at) VALUES (?, ?,"
                    " 'member_choice', strftime("
                    "'%Y-%m-%dT%H:%M:%S+00:00', 'now',"
                    + ", ".join("?" for _ in modifiers) + "))",
                    (dev, cid, *modifiers))

    # Just inside the window: counts, quota exhausted.
    dev_in = _dev("quota-in")
    seed(dev_in, ("-30 days", "+5 minutes"),
         ["UK02", "UK03", "CA02"])
    assert database.member_choice_opens_last_30d(dev_in) == 3
    assert database.member_choice_remaining(dev_in) == 0
    assert database.grant_member_choice_unlock(dev_in, "CA03") is None

    # Just outside the window: does not count, grant succeeds.
    dev_out = _dev("quota-out")
    seed(dev_out, ("-30 days", "-5 minutes"),
         ["UK02", "UK03", "CA02"])
    assert database.member_choice_opens_last_30d(dev_out) == 0
    assert database.member_choice_remaining(dev_out) == 3
    assert database.grant_member_choice_unlock(dev_out, "CA03") == 2
    assert database.member_choice_opens_last_30d(dev_out) == 1

    # Mixed ages: only the in-window row counts.
    dev_mixed = _dev("quota-mixed")
    seed(dev_mixed, ("-29 days",), ["UK02"])
    seed(dev_mixed, ("-31 days",), ["UK03"])
    assert database.member_choice_opens_last_30d(dev_mixed) == 1
    assert database.member_choice_remaining(dev_mixed) == 2


# ---------- review round 2 A: summary body atomicity + old-summary lineage ----------

def _second_consolidation_payload():
    return ('{"memories": [{"kind": "note", "text": "他开始每天晨跑",'
            ' "emotion": "坚定", "importance": 0.7}],'
            ' "persona_summary": "我是Maggie，我们聊过晨跑，越来越默契。"}')


def test_content_writer_failure_rolls_back_body_edges_and_record():
    """P0: content_writer runs in the publish transaction — a crash
    inside it leaves old body, old edges and old record untouched."""
    dev = _dev("writer-crash")
    l1 = _user_letter(dev, "第一封信，聊聊阳台的薄荷。")
    eligibility.evaluate_letter(l1)
    summary_id = eligibility.persona_summary_id(dev, CHAR)
    snap = eligibility.snapshot_versions([(l1["id"], "letter")])
    assert eligibility.commit_lineage_and_publish(
        summary_id, "persona_summary", [(l1["id"], "letter")], snap,
        replace=True,
        content_writer=evolution._persona_summary_writer(
            dev, CHAR, "旧摘要正文", "llm")) is True
    assert database.get_persona(dev, CHAR)["summary"] == "旧摘要正文"
    old_version = eligibility.get_eligibility(
        summary_id, "persona_summary")["eligibility_version"]

    l2 = _user_letter(dev, "第二封信，聊聊周末爬山。")
    eligibility.evaluate_letter(l2)
    snap2 = eligibility.snapshot_versions(
        [(l1["id"], "letter"), (l2["id"], "letter")])

    def crashing_writer(conn):
        conn.execute(
            "UPDATE persona SET summary = ?, summary_source = 'llm'"
            " WHERE device_id = ? AND character_id = ?",
            (database.encrypt_text("新摘要正文"), dev, CHAR))
        raise RuntimeError("simulated crash inside writer")

    with pytest.raises(RuntimeError):
        eligibility.commit_lineage_and_publish(
            summary_id, "persona_summary",
            [(l1["id"], "letter"), (l2["id"], "letter")], snap2,
            content_writer=crashing_writer)
    persona = database.get_persona(dev, CHAR)
    assert persona["summary"] == "旧摘要正文"
    assert eligibility.lineage_sources(summary_id, "persona_summary") == [
        (str(l1["id"]), "letter")]
    record = eligibility.get_eligibility(summary_id, "persona_summary")
    assert record["eligibility"] == "eligible"
    assert record["eligibility_version"] == old_version

    def sqlite_writer(conn):
        conn.execute(
            "UPDATE persona SET summary = ?"
            " WHERE device_id = ? AND character_id = ?",
            (database.encrypt_text("新摘要正文"), dev, CHAR))
        conn.execute("INSERT INTO no_such_table VALUES (1)")

    # sqlite3.Error inside the writer: False after rollback.
    assert eligibility.commit_lineage_and_publish(
        summary_id, "persona_summary",
        [(l1["id"], "letter"), (l2["id"], "letter")], snap2,
        content_writer=sqlite_writer) is False
    assert database.get_persona(dev, CHAR)["summary"] == "旧摘要正文"
    assert eligibility.lineage_sources(summary_id, "persona_summary") == [
        (str(l1["id"]), "letter")]
    assert eligibility.get_eligibility(
        summary_id, "persona_summary")["eligibility_version"] == old_version

    # Success: body, edges and record swap together.
    assert eligibility.commit_lineage_and_publish(
        summary_id, "persona_summary",
        [(l1["id"], "letter"), (l2["id"], "letter")], snap2,
        content_writer=evolution._persona_summary_writer(
            dev, CHAR, "新摘要正文", "llm")) is True
    assert database.get_persona(dev, CHAR)["summary"] == "新摘要正文"
    assert set(eligibility.lineage_sources(
        summary_id, "persona_summary")) == {
            (str(l1["id"]), "letter"), (str(l2["id"]), "letter")}
    assert eligibility.get_eligibility(
        summary_id, "persona_summary")["eligibility_version"] == \
        old_version + 1


def test_old_summary_version_only_change_during_generation_rejects():
    """P0: the snapshot covers the old summary object itself — a
    pure version bump during generation rejects the publish."""
    dev = _dev("summary-toctou")
    _user_letter(dev, "最近在阳台种了薄荷，长得很好，心情也不错。")
    with patch("app.evolution.chat_complete",
               return_value=_fake_consolidation_payload()):
        out = evolution.run_consolidation(dev, CHAR, force=True)
    assert out["status"] == "done", out
    old_summary = database.get_persona(dev, CHAR)["summary"]
    summary_id = eligibility.persona_summary_id(dev, CHAR)
    old_edges = eligibility.lineage_sources(summary_id, "persona_summary")

    _user_letter(dev, "我开始每天晨跑了，跑完神清气爽。")
    bumped = {}

    def fake_chat(system, user, **kw):
        # Only the old summary's own version moves (still eligible).
        bumped["version"] = eligibility.set_eligibility(
            summary_id, "persona_summary", "eligible"
        )["eligibility_version"]
        return _second_consolidation_payload()

    with patch("app.evolution.chat_complete", side_effect=fake_chat):
        out2 = evolution.run_consolidation(dev, CHAR, force=True)
    assert out2["status"] == "pending", out2
    assert database.get_consolidation_applied(
        out2["idempotency_key"]) is None
    assert len(database.list_consolidation_pending(dev, CHAR)) == 1
    # New memory never published; old summary body/edges untouched,
    # record version is exactly the manual bump (publish added none).
    new = [m for m in database.list_memories(dev, CHAR)
           if m["text"] == "他开始每天晨跑"]
    assert len(new) == 1
    assert eligibility.is_eligible(new[0]["id"], "memory") is False
    assert database.get_persona(dev, CHAR)["summary"] == old_summary
    assert eligibility.lineage_sources(
        summary_id, "persona_summary") == old_edges
    record = eligibility.get_eligibility(summary_id, "persona_summary")
    assert record["eligibility"] == "eligible"
    assert record["eligibility_version"] == bumped["version"]
    # The unpublished memory text stays out (the letter excerpt
    # itself, "我开始每天晨跑了", is ordinary context).
    assert "他开始每天晨跑" not in build_reply_context(
        dev, CHAR, query_text="晨跑")


def test_old_summary_source_invalidated_excludes_new_memory():
    """P0: distilled memories lineage to the old summary object;
    the new summary keeps old edges + new sources, never itself."""
    dev = _dev("summary-lineage")
    l1 = _user_letter(dev, "最近在阳台种了薄荷，长得很好，心情也不错。")
    with patch("app.evolution.chat_complete",
               return_value=_fake_consolidation_payload()):
        assert evolution.run_consolidation(
            dev, CHAR, force=True)["status"] == "done"
    # Keep round-1 memory out of round-2 input so the only path
    # from l1 to the new memory is through the old summary.
    memory1 = database.list_memories(dev, CHAR)[0]
    database.update_memory(memory1["id"], {"disabled": 1})
    # Pin l1/last_run into the past so round-2 events contain l2
    # only (second-resolution timestamps would otherwise re-include
    # l1 and give the new memory a direct l1 edge).
    conn = database.connect()
    try:
        conn.execute(
            "UPDATE letters SET created_at = '2020-01-01 00:00:00'"
            " WHERE id = ?", (l1["id"],))
        conn.commit()
    finally:
        conn.close()
    database.set_consolidation_last_run(
        dev, CHAR, "2020-06-01 00:00:00")

    l2 = _user_letter(dev, "我开始每天晨跑了，跑完神清气爽。")
    with patch("app.evolution.chat_complete",
               return_value=_second_consolidation_payload()):
        out = evolution.run_consolidation(dev, CHAR, force=True)
    assert out["status"] == "done", out
    summary_id = eligibility.persona_summary_id(dev, CHAR)
    memory2 = [m for m in database.list_memories(dev, CHAR)
               if m["text"] == "他开始每天晨跑"][0]
    assert set(eligibility.lineage_sources(memory2["id"], "memory")) == {
        (str(l2["id"]), "letter"), (summary_id, "persona_summary")}
    summary_sources = set(eligibility.lineage_sources(
        summary_id, "persona_summary"))
    assert summary_sources == {
        (str(l1["id"]), "letter"), (str(l2["id"]), "letter")}
    assert (summary_id, "persona_summary") not in summary_sources
    assert eligibility.is_eligible(memory2["id"], "memory") is True

    # The old summary's source falls: summary and the memory
    # distilled with it in the prompt fall too, even though l2
    # itself is still eligible.
    eligibility.set_eligibility(l1["id"], "letter", "ineligible")
    assert eligibility.is_eligible(l2["id"], "letter") is True
    assert eligibility.is_eligible(summary_id, "persona_summary") is False
    assert eligibility.is_eligible(memory2["id"], "memory") is False
    kept = eligibility.filter_eligible_memories(
        database.list_memories(dev, CHAR))
    assert memory2["id"] not in [m["id"] for m in kept]
    ctx = build_reply_context(dev, CHAR, query_text="晨跑")
    assert "他开始每天晨跑" not in ctx
    assert "越来越默契" not in ctx


def test_rule_summary_written_atomically_with_lineage():
    """P0: the rule-based summary also goes through content_writer
    (body + lineage + eligibility together), not update_persona."""
    dev = _dev("rule-writer")
    letter = _user_letter(dev, "最近在阳台种了薄荷，长得很好。")
    with patch("app.evolution.chat_complete",
               side_effect=evolution.LLMNotConfigured("no key")):
        out = evolution.run_consolidation(dev, CHAR, force=True)
    assert out["status"] == "done", out
    assert out["persona_updated"] is True
    persona = database.get_persona(dev, CHAR)
    assert persona["summary_source"] == "rule"
    assert persona["summary"]
    summary_id = eligibility.persona_summary_id(dev, CHAR)
    assert eligibility.lineage_sources(summary_id, "persona_summary") == [
        (str(letter["id"]), "letter")]
    assert eligibility.is_eligible(summary_id, "persona_summary") is True
