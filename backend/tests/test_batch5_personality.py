"""Batch 5 (定稿 §6/§7/§10): F dual-dimension evolution + five
discrete personality tags + persona_summary versions.

Acceptance mapping (§10 Batch 5):
- 断联口吻探针通过且阶段不降: cadence quiet/dormant context
  notes + stage/depth high-water marks.
- 21 人标签标定表定版: CHARACTER_TAGS covers all 21, values in
  the controlled vocabularies.
- 21 人区分度测试: deterministic offline check — every character's
  five-tag tuple and behaviour block is unique, every tag actually
  varies across the cast. (Live-LLM distinctness is a Release
  Gate judgement, not a CI assertion.)
- summary 可回滚: version archive + diff + rollback gates.
"""
import itertools
import os
import tempfile
from datetime import datetime, timedelta, timezone

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-batch5-test-")
os.environ["JWT_SECRET"] = "test-secret"

from app import database, eligibility, evolution, personality  # noqa: E402
from app.characters import CHARACTER_IDS  # noqa: E402
from app.context import build_reply_context  # noqa: E402

database.init_db()
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


# ---- calibration table + distinctness ----

def test_calibration_covers_21_with_controlled_values():
    assert set(personality.CHARACTER_TAGS) == set(CHARACTER_IDS)
    assert len(personality.CHARACTER_TAGS) == 21
    for cid, tags in personality.CHARACTER_TAGS.items():
        assert set(tags) == set(personality.TAG_VALUES), cid
        for key, value in tags.items():
            assert value in personality.TAG_VALUES[key], (cid, key)


def test_distinctness_tuples_and_behavior_blocks_unique():
    tuples = [tuple(tags[k] for k in personality.TAG_VALUES)
              for tags in personality.CHARACTER_TAGS.values()]
    assert len(set(tuples)) == 21
    blocks_zh = ["\n".join(personality.behavior_lines(cid, False))
                 for cid in CHARACTER_IDS]
    blocks_en = ["\n".join(personality.behavior_lines(cid, True))
                 for cid in CHARACTER_IDS]
    assert len(set(blocks_zh)) == 21
    assert len(set(blocks_en)) == 21
    # Every tag actually varies (a constant tag distinguishes nobody),
    # including the two staged last in the 定稿 (initiative/humor).
    for key in personality.TAG_VALUES:
        values = {t[key] for t in personality.CHARACTER_TAGS.values()}
        assert len(values) >= 2, key


def test_reply_length_tag_caps_tokens():
    assert personality.reply_max_tokens("US02", False) == 900   # short
    assert personality.reply_max_tokens("SG01", True) == 700    # short
    assert personality.reply_max_tokens("US01", False) == 1600  # medium
    assert personality.reply_max_tokens("US05", False) == 2500  # long
    assert personality.reply_max_tokens("US05", True) == 1800
    # Unknown character falls back to medium, never crashes.
    assert personality.reply_max_tokens("XX99", False) == 1600


def test_context_injects_tag_behavior_both_languages():
    ctx_zh = build_reply_context("b5-ctx", "US02", query_text="你好")
    assert "信件长度：约 300–500 字" in ctx_zh
    assert "犀利坦诚" in ctx_zh
    assert "拆成这周能做的一件小事" in ctx_zh
    ctx_en = build_reply_context("b5-ctx", "US02",
                                 query_text="hello there", language="en")
    assert "about 180–300 words" in ctx_en
    assert "frankly blunt" in ctx_en


# ---- cadence + stage never downgrades ----

def test_cadence_state_machine_and_dormant_recovery():
    f = evolution.cadence_state_for_gap
    assert f(None) == "active"
    assert f(0) == "active" and f(30) == "active"
    assert f(31) == "quiet" and f(90) == "quiet"
    assert f(91) == "dormant" and f(400) == "dormant"
    # Dormant recovery takes 1-2 exchanges.
    assert f(3, previous_state="dormant") == "quiet"
    assert f(3, previous_state="quiet") == "active"


def test_record_interaction_cadence_and_familiarity_decay():
    dev = "b5-cadence"
    database.update_persona(dev, "US01", {
        "relationship_stage": "知己", "relationship_depth": 4,
        "interaction_count": 20, "interaction_familiarity": 0.95,
        "last_interaction_at": (NOW - timedelta(days=200)).isoformat()})
    p = evolution.record_interaction(dev, "US01", event="letter", now=NOW)
    assert p["cadence_state"] == "dormant"
    assert p["cadence_gap_days"] == 200
    # Stage/depth are high-water marks: 200 days of silence moves
    # cadence + familiarity only, never the stage.
    assert p["relationship_stage"] == "知己"
    assert p["relationship_depth"] >= 4
    # Familiarity decayed toward the 知己 floor 0.65, then +0.05
    # recovery for this letter; still well below the old 0.95.
    assert 0.65 <= p["interaction_familiarity"] < 0.95
    # Next timely letter: quiet warm-up, then active.
    p = evolution.record_interaction(
        dev, "US01", event="letter", now=NOW + timedelta(days=3))
    assert p["cadence_state"] == "quiet"
    p = evolution.record_interaction(
        dev, "US01", event="letter", now=NOW + timedelta(days=6))
    assert p["cadence_state"] == "active"
    assert p["relationship_stage"] == "知己"


def test_stage_and_depth_never_downgrade_on_dip():
    dev = "b5-nodowngrade"
    database.update_persona(dev, "UK01", {
        "relationship_stage": "默契", "relationship_depth": 3,
        "interaction_count": 7})
    # No letters/memories behind this persona: depth_score() is 0
    # and count alone would compute 熟悉 — neither may downgrade.
    p = evolution.record_interaction(dev, "UK01", event="letter", now=NOW)
    assert p["relationship_stage"] == "默契"
    assert p["relationship_depth"] == 3


def test_familiarity_floor_by_stage():
    d = evolution.decayed_familiarity
    assert d(0.95, 10, "知己") == 0.95          # within quiet window
    assert d(0.95, 60, "知己") == 0.90          # one full 30d step
    assert d(0.95, 5000, "知己") == 0.65        # floor, never below
    assert d(0.4, 5000, "初识") == 0.2
    assert d(0.8, 5000, "默契") == 0.55


def test_cadence_context_notes_no_blame():
    dev = "b5-cadence-ctx"
    database.update_persona(dev, "CA01", {
        "relationship_stage": "知己", "cadence_state": "dormant",
        "interaction_count": 20})
    ctx = build_reply_context(dev, "CA01", query_text="好久不见")
    assert "很久没写信了" in ctx and "不指责" in ctx
    assert "关系阶段没有退步" in ctx and "知己" in ctx
    database.update_persona(dev, "CA01", {"cadence_state": "quiet"})
    ctx_en = build_reply_context(dev, "CA01", query_text="hi again",
                                 language="en")
    assert "long-time-no-see" in ctx_en and "no blame" in ctx_en
    database.update_persona(dev, "CA01", {"cadence_state": "active"})
    ctx_active = build_reply_context(dev, "CA01", query_text="你好")
    assert "很久没写信了" not in ctx_active
    assert "隔了一段时间" not in ctx_active


# ---- emotion / discomfort / conflict drive tone ----

def test_emotion_drives_tone_and_suppresses_humor():
    # AU02 is natural-humor; a grief letter suppresses jokes.
    ctx = build_reply_context("b5-emotion", "AU02",
                              query_text="我父亲上周去世了，我很难过。")
    assert "经历丧失" in ctx
    assert "这一封不用玩笑" in ctx
    assert "自然幽默" not in ctx
    ctx_happy = build_reply_context("b5-emotion", "AU02",
                                    query_text="我升职了，太开心了！")
    assert "真心替对方高兴" in ctx_happy
    assert "自然幽默" in ctx_happy


def test_discomfort_lowers_initiative_conflict_repairs():
    # US03 is proactive-initiative; discomfort overrides it.
    ctx = build_reply_context("b5-discomfort", "US03",
                              query_text="别问了，这个太私人，我不想聊这个。")
    assert "降低主动性" in ctx
    assert "主动开新话题" not in ctx
    ctx2 = build_reply_context("b5-discomfort", "US03",
                               query_text="你根本不懂我，别敷衍我。")
    assert "先修复" in ctx2


def test_pride_dead_field_deleted():
    dev = "b5-pride"
    p = database.update_persona(
        dev, "US01", {"traits": {"warmth": 0.6, "pride": 0.9}})
    assert p["traits"] == {"warmth": 0.6}
    assert "pride" not in database.get_persona(dev, "US01")["traits"]


# ---- summary versions + rollback ----

def test_summary_versions_archive_diff_and_rollback():
    dev = "b5-summary"
    for lid in ("111", "222"):
        eligibility.set_eligibility(
            lid, "letter", eligibility.ELIGIBLE, reason_code="test")
    database.update_persona(dev, "US01", {
        "summary": "我是 Maggie，刚认识这位笔友。", "summary_source": "llm",
        "summary_sources": [("111", "letter")]})
    database.update_persona(dev, "US01", {
        "summary": "我是 Maggie，我们已经聊了很多书。", "summary_source": "llm",
        "summary_sources": [("222", "letter")]})
    # Unchanged summary mints no version.
    database.update_persona(dev, "US01", {
        "summary": "我是 Maggie，我们已经聊了很多书。", "summary_source": "llm",
        "summary_sources": [("222", "letter")]})
    versions = database.list_persona_summary_versions(dev, "US01")
    assert [v["version_no"] for v in versions] == [1, 2]
    assert "聊了很多书" in versions[1]["diff"]
    assert database.get_persona(dev, "US01")["summary_version"] == 2
    out = evolution.rollback_persona_summary(dev, "US01", 1)
    assert out["ok"] and out["rolled_back_to"] == 1
    p = database.get_persona(dev, "US01")
    assert p["summary"] == "我是 Maggie，刚认识这位笔友。"
    # Rollback mints a new version; history is not rewritten.
    assert p["summary_version"] == 3
    versions = database.list_persona_summary_versions(dev, "US01")
    assert versions[2]["change_reason"] == "rollback_to_v1"


def test_rollback_refuses_unknown_provenance_and_missing_version():
    dev = "b5-summary-legacy"
    database.update_persona(dev, "US01", {
        "summary": "旧版摘要", "summary_source": "llm",
        "summary_sources": None})
    out = evolution.rollback_persona_summary(dev, "US01", 1)
    assert out == {"ok": False, "reason": "provenance_not_recorded"}
    out = evolution.rollback_persona_summary(dev, "US01", 99)
    assert out == {"ok": False, "reason": "version_not_found"}


def test_rollback_blocked_when_snapshot_source_ineligible():
    dev = "b5-summary-source"
    # A source letter that is crisis-ineligible.
    eligibility.set_eligibility(
        "424242", "letter", eligibility.INELIGIBLE,
        reason_code="test")
    database.update_persona(dev, "US01", {
        "summary": "由那封信提炼的摘要", "summary_source": "llm",
        "summary_sources": [("424242", "letter")]})
    database.update_persona(dev, "US01", {
        "summary": "后来的摘要", "summary_source": "llm",
        "summary_sources": [("222", "letter")]})
    out = evolution.rollback_persona_summary(dev, "US01", 1)
    assert out["ok"] is False
    assert out["reason"] == "source_not_eligible"
    assert database.get_persona(dev, "US01")["summary"] == "后来的摘要"


def test_summary_bodies_encrypted_at_rest():
    dev = "b5-summary-enc"
    database.update_persona(dev, "US01", {
        "summary": "明文不应落盘XYZ", "summary_source": "llm",
        "summary_sources": []})
    with database.connect() as conn:
        row = conn.execute(
            "SELECT summary, diff FROM persona_summary_versions"
            " WHERE device_id = ?", (dev,)).fetchone()
    assert "明文不应落盘XYZ" not in row["summary"]
    assert "明文不应落盘XYZ" not in (row["diff"] or "")


def test_persona_dict_exposes_batch5_state():
    from app.context import build_reply_context_dict
    d = build_reply_context_dict("b5-dict", "HK01", query_text="你好")
    persona = d["persona"]
    assert persona["cadence_state"] == "active"
    assert persona["personality_tags"]["humor_style"] == "light"
    assert "relationship_depth" in persona
    assert "interaction_familiarity" in persona
    assert "summary_version" in persona

def test_rollback_switches_lineage_to_target_sources():
    """小伟 Batch5 P1-1: after rollback the summary's lineage must
    be the TARGET version's sources, so invalidating one blanks
    the resurrected text through the eligibility gate."""
    dev = "b5-summary-lineage"
    for lid in ("111", "222"):
        eligibility.set_eligibility(
            lid, "letter", eligibility.ELIGIBLE, reason_code="test")
    database.update_persona(dev, "US01", {
        "summary": "旧摘要，由111提炼", "summary_source": "llm",
        "summary_sources": [("111", "letter")]})
    database.update_persona(dev, "US01", {
        "summary": "新摘要，由222提炼", "summary_source": "llm",
        "summary_sources": [("222", "letter")]})
    sid = eligibility.persona_summary_id(dev, "US01")
    # Simulate the published state: current lineage = [222].
    eligibility.clear_lineage_edges(sid, eligibility.TYPE_PERSONA_SUMMARY)
    eligibility.add_lineage_edge(
        sid, eligibility.TYPE_PERSONA_SUMMARY, "222", "letter")
    out = evolution.rollback_persona_summary(dev, "US01", 1)
    assert out["ok"], out
    assert database.get_persona(dev, "US01")["summary"] == "旧摘要，由111提炼"
    assert eligibility.lineage_sources(
        sid, eligibility.TYPE_PERSONA_SUMMARY) == [("111", "letter")]
    assert eligibility.is_eligible(
        sid, eligibility.TYPE_PERSONA_SUMMARY)
    # Deleting/invalidating the target source now blanks it.
    eligibility.set_eligibility(
        "111", "letter", eligibility.INELIGIBLE, reason_code="test")
    assert not eligibility.is_eligible(
        sid, eligibility.TYPE_PERSONA_SUMMARY)


def test_empty_or_missing_sources_are_unknown_provenance():
    """小伟 Batch5 P1-2: [] and omitted summary_sources both mean
    provenance not recorded — rollback refused, and a direct write
    never snapshots the previous version's lineage."""
    dev = "b5-summary-empty"
    eligibility.set_eligibility(
        "111", "letter", eligibility.ELIGIBLE, reason_code="test")
    database.update_persona(dev, "US01", {
        "summary": "空出处摘要", "summary_source": "llm",
        "summary_sources": []})
    assert database.list_persona_summary_versions(
        dev, "US01")[0]["sources"] is None
    out = evolution.rollback_persona_summary(dev, "US01", 1)
    assert out == {"ok": False, "reason": "provenance_not_recorded"}
    # Omitted sources: even with live lineage edges present, the
    # archived snapshot must be None, not the old edges.
    sid = eligibility.persona_summary_id(dev, "US01")
    eligibility.add_lineage_edge(
        sid, eligibility.TYPE_PERSONA_SUMMARY, "111", "letter")
    database.update_persona(dev, "US01", {
        "summary": "没写出处的直写摘要", "summary_source": "llm"})
    versions = database.list_persona_summary_versions(dev, "US01")
    assert versions[-1]["sources"] is None
    out = evolution.rollback_persona_summary(
        dev, "US01", versions[-1]["version_no"])
    assert out == {"ok": False, "reason": "provenance_not_recorded"}



def test_cadence_snapshot_per_letter_drives_reply_tone():
    """Review P1: reply tone uses the letter's arrival snapshot,
    not persona cadence at generation time."""
    from app.context import build_reply_context_with_memories
    dev = "b5-cadence-snap"
    database.update_persona(dev, "US01", {"cadence_state": "active"})
    ctx, _ = build_reply_context_with_memories(
        dev, "US01", query_text="好久不见", cadence_state="dormant")
    assert "很久没写信了" in ctx
    letter = database.create_user_letter(
        dev, "US01", "好久不见", "2026-12-24T00:00:00+00:00", False)
    database.set_letter_cadence_snapshot(letter["id"], "dormant", 200)
    got = database.get_letter(dev, letter["id"])
    assert got["cadence_state_snapshot"] == "dormant"
    assert got["cadence_gap_days_snapshot"] == 200


def test_last_interaction_backfill_from_letters():
    """Review P1: legacy persona NULL last_interaction_at seeds
    from latest user letter at init/migration."""
    dev = "b5-backfill"
    database.get_persona(dev, "US01")
    letter = database.create_user_letter(
        dev, "US01", "旧信", "2026-01-01T00:00:00+00:00", True)
    with database.connect() as conn:
        conn.execute(
            "UPDATE letters SET created_at = '2026-06-01 10:00:00'"
            " WHERE id = ?", (letter["id"],))
        conn.execute(
            "UPDATE persona SET last_interaction_at = NULL"
            " WHERE device_id = ?", (dev,))
    database._migrate_persona_last_interaction()
    p = database.get_persona(dev, "US01")
    assert p["last_interaction_at"] == "2026-06-01 10:00:00"


def test_incremental_summary_archive_inherits_old_sources():
    """Review P1 (Gemini): archived provenance of an incremental
    summary includes inherited old lineage + new inputs."""
    dev = "b5-summary-inherit"
    for lid in ("111", "222"):
        eligibility.set_eligibility(
            lid, "letter", eligibility.ELIGIBLE, reason_code="test")
    database.update_persona(dev, "US01", {
        "summary": "旧摘要", "summary_source": "llm",
        "summary_sources": [("111", "letter")]})
    sid = eligibility.persona_summary_id(dev, "US01")
    eligibility.evaluate_text(
        sid, eligibility.TYPE_PERSONA_SUMMARY, "旧摘要")
    eligibility.clear_lineage_edges(sid, eligibility.TYPE_PERSONA_SUMMARY)
    eligibility.add_lineage_edge(
        sid, eligibility.TYPE_PERSONA_SUMMARY, "111", "letter")
    snapshot = eligibility.snapshot_versions(
        [("222", "letter"), (sid, eligibility.TYPE_PERSONA_SUMMARY),
         ("111", "letter")])
    out = evolution._apply_llm_consolidation(
        dev, "US01", {"memories": [], "persona_summary": "新摘要，增量提炼"},
        source_letter_ids=[222], source_memory_ids=[],
        snapshot=snapshot, summary_replace_lineage=False,
        source_summary_id=sid)
    assert out["persona_updated"], out
    versions = database.list_persona_summary_versions(dev, "US01")
    assert set(map(tuple, versions[-1]["sources"])) == {
        ("111", "letter"), ("222", "letter")}
