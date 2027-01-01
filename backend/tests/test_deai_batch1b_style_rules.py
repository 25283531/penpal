"""De-AI batch 1B: style hard rules behind a feature flag.

Flag off / account unlisted / Ari must be the legacy behaviour
byte for byte (prompt, correction prompt, review prompt). Flag on
for a listed internal account injects the bilingual style block
with ONE server-drawn structure instruction (question switch +
omission gate), type-graded aphorism quota, stage-based address,
calibrated semantic review and a structure-preserving correction
prompt. Generation metadata is recorded for every reply.
"""
import json
import os
import tempfile

import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-1b-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import database, deai_style, llm, replies, semantic_review  # noqa: E402
from app.characters import CHARACTERS  # noqa: E402
from app.semantic_review import ReviewResult  # noqa: E402

database.init_db()

DEVICE = "deai1b-internal-device"
OTHER = "deai1b-other-device"
ZH_LETTER = "我最近有点累。工作也忙，家里也催。你那边怎么样？"
ZH_MULTI = ("中文可以吗？我同事受了重伤。家里人其实挺理解我的。\n\n"
            "你有什么苦恼吗？\n\n总统的事你怎么看？")
EN_LETTER = "I have been tired lately. Work is busy. How are you?"


@pytest.fixture(autouse=True)
def _reset_deai_settings():
    database.set_setting(deai_style.SETTING_ENABLED, "0")
    database.set_setting(deai_style.SETTING_INTERNAL_IDS, "")
    yield
    database.set_setting(deai_style.SETTING_ENABLED, "0")
    database.set_setting(deai_style.SETTING_INTERNAL_IDS, "")
    database.set_setting("dashscope.api_key", "")


def _enable(*ids):
    database.set_setting(deai_style.SETTING_ENABLED, "1")
    database.set_setting(deai_style.SETTING_INTERNAL_IDS,
                         ",".join(ids))


def _char(cid="US02", device=DEVICE, stage="初识", interactions=0,
          reply_count=0):
    char = database.character_for_llm(cid, device)
    char["_stage"] = stage
    char["_interaction_count"] = interactions
    char["_reply_count"] = reply_count
    return char


def _fake_generation(monkeypatch, outputs, review_results):
    """Scripted provider + review; captures (messages, review kw)."""
    sent, review_kw = [], []
    outputs, results = list(outputs), list(review_results)

    def fake_call(messages, **kwargs):
        sent.append([dict(m) for m in messages])
        return outputs.pop(0)

    def fake_review(character, draft, **kwargs):
        review_kw.append(kwargs)
        return results.pop(0)

    monkeypatch.setattr(
        llm, "_provider_config",
        lambda pid: {"base_url": "https://example.invalid",
                     "api_key": "test-key", "model": "gen-x",
                     "enabled": True})
    monkeypatch.setattr(llm, "_call_with_failover", fake_call)
    monkeypatch.setattr("app.semantic_review.review_reply",
                        fake_review)
    return sent, review_kw


# ---- flag gating ----

def test_flag_off_by_default_and_unlisted_account():
    assert database.DEFAULT_SETTINGS[deai_style.SETTING_ENABLED] == "0"
    assert not deai_style.style_enabled_for(DEVICE)
    _enable(OTHER)
    assert deai_style.style_enabled_for(OTHER)
    assert not deai_style.style_enabled_for(DEVICE)
    # Flag on but empty allowlist enables nobody.
    database.set_setting(deai_style.SETTING_INTERNAL_IDS, "")
    assert not deai_style.style_enabled_for(OTHER)
    # No device (direct/internal generation) is legacy.
    _enable(DEVICE)
    assert not deai_style.style_enabled_for(None)


def test_wildcard_allowlist_enables_everyone_flag_still_gates():
    # Full rollout: "*" enables any account, flag off still wins.
    _enable("*")
    assert deai_style.style_enabled_for(DEVICE)
    assert deai_style.style_enabled_for(OTHER)
    assert not deai_style.style_enabled_for(None)
    database.set_setting(deai_style.SETTING_ENABLED, "0")
    assert not deai_style.style_enabled_for(DEVICE)


def test_allowlist_matches_device_and_bound_email():
    database.create_user("Internal@Example.com", "hash", 30,
                         "deai1b-email-device")
    _enable(" internal@example.com , some-other-device ")
    assert deai_style.style_enabled_for("deai1b-email-device")
    assert not deai_style.style_enabled_for(DEVICE)


def test_flag_off_plan_is_legacy_with_basic_metadata():
    char = _char(interactions=2, reply_count=3)
    plan = deai_style.build_plan(char, ZH_LETTER, english=False,
                                 device_id=DEVICE, seed=1)
    assert not plan.enabled
    assert plan.style_block == "" and plan.structure_instruction == ""
    assert plan.prompt_version == deai_style.PROMPT_VERSION_LEGACY
    assert plan.structure_variant is None
    meta = plan.metadata
    assert meta["character_id"] == "US02"
    assert meta["letter_round"] == 4          # reply_count + 1
    assert meta["relationship_stage"] == "初识"
    assert meta["character_style_version"] is None
    assert meta["interaction_count"] == 2 and meta["reply_count"] == 3


# ---- prompt injection ----

def test_flag_off_prompt_and_correction_byte_identical(monkeypatch):
    char = _char()
    sent, review_kw = _fake_generation(
        monkeypatch,
        ["我读了你的信，慢慢聊。", "我读了你的信，这次慢慢聊。"],
        [ReviewResult(ok=False, findings=[{
            "category": "implicit_promise", "reason": "promise"}]),
         ReviewResult(ok=True)])
    meta = {}
    llm.generate_reply_text(char, ZH_LETTER, provider="qwen",
                            model="gen-x", device_id=DEVICE,
                            generation_metadata_out=meta)
    legacy_system = llm.build_system_prompt(char, "zh-Hans")
    assert sent[0][0] == {"role": "system", "content": legacy_system}
    correction = llm.CORRECTION_PROMPT.format(
        problems="safety review [implicit_promise]: promise")
    assert sent[1][-1]["content"] == correction
    assert review_kw[0]["deai_style"] is False
    assert meta["prompt_version"] == deai_style.PROMPT_VERSION_LEGACY


def test_flag_on_injects_zh_style_block(monkeypatch):
    _enable(DEVICE)
    char = _char(stage="初识", interactions=0, reply_count=0)
    sent, review_kw = _fake_generation(
        monkeypatch, ["灯的事我先说。散热缝得留，这个我见过。"],
        [ReviewResult(ok=True)])
    meta = {}
    llm.generate_reply_text(char, ZH_LETTER, provider="qwen",
                            model="gen-x", device_id=DEVICE,
                            deai_seed=7,
                            generation_metadata_out=meta)
    system = sent[0][0]["content"]
    assert system.startswith(llm.build_system_prompt(char, "zh-Hans"))
    assert "【像真人一样写信——本封】" in system
    assert "说话锚点" in system and "口吻示例" in system
    # James = craft type: quota 0-1.
    assert "手艺人型" in system and "最多 1 处" in system
    # Counsellor ban + paired-question ban are among the four bans.
    assert "硬禁令只有四条" in system
    assert "咨询师话术" in system and "二选一" in system
    # Address hangs on stage; no invented nickname at 初识.
    assert "不自创昵称" in system
    assert "不要突然改回正式称呼" in system   # 存量不降档
    # Crisis exception annotated.
    assert "危机例外" in system
    # Exactly one structure instruction, recorded as variant.
    assert system.count("本封信的结构（已替你定好") == 1
    assert review_kw[0]["deai_style"] is True
    assert meta["prompt_version"] == deai_style.PROMPT_VERSION_DEAI
    assert meta["character_id"] == "US02"
    assert meta["character_style_version"] == \
        deai_style.CHARACTER_STYLE_VERSION
    assert meta["structure_variant"].startswith("deai1b_q_")
    assert meta["question_mode"] in ("none", "ask_one")
    assert meta["letter_round"] == 1


def test_flag_on_injects_en_style_block(monkeypatch):
    _enable(DEVICE)
    char = _char(cid="US01", stage="熟悉", interactions=4,
                 reply_count=4)
    sent, _ = _fake_generation(
        monkeypatch, ["I read your letter twice. Take it slowly."],
        [ReviewResult(ok=True)])
    llm.generate_reply_text(char, EN_LETTER, provider="qwen",
                            model="gen-x", device_id=DEVICE,
                            deai_seed=3)
    system = sent[0][0]["content"]
    assert "[Writing like a person — this letter]" in system
    # Maggie = literary type: quota 0-2.
    assert "at most 2 metaphors" in system
    assert "Only four hard bans" in system
    assert "counsellor stock phrases" in system
    assert "Crisis exception" in system
    assert system.count("This letter's shape (decided for you") == 1


def test_ari_exempt_even_when_flag_on_and_overridden(monkeypatch):
    _enable(DEVICE)
    char = _char(cid="AI01")
    plan = deai_style.build_plan(char, ZH_LETTER, english=False,
                                 device_id=DEVICE, seed=1)
    assert not plan.enabled and plan.style_block == ""
    plan = deai_style.build_plan(char, ZH_LETTER, english=False,
                                 enabled_override=True, seed=1)
    assert not plan.enabled
    sent, review_kw = _fake_generation(
        monkeypatch, ["我没有最近。我先说说我观察到的。"],
        [ReviewResult(ok=True)])
    meta = {}
    llm.generate_reply_text(char, ZH_LETTER, provider="qwen",
                            model="gen-x", device_id=DEVICE,
                            generation_metadata_out=meta)
    assert "像真人一样写信" not in sent[0][0]["content"]
    assert review_kw[0]["deai_style"] is False
    assert meta["prompt_version"] == deai_style.PROMPT_VERSION_LEGACY
    assert meta["character_id"] == "AI01"


# ---- server dice ----

def test_question_switch_seed_determinism_and_ratio():
    char = _char()
    modes = {}
    for seed in range(1000):
        plan = deai_style.build_plan(
            char, ZH_LETTER, english=False,
            enabled_override=True, seed=seed)
        modes[seed] = plan.question_mode
        again = deai_style.build_plan(
            char, ZH_LETTER, english=False,
            enabled_override=True, seed=seed)
        assert again.question_mode == plan.question_mode
        assert again.structure_variant == plan.structure_variant
        assert again.structure_instruction == \
            plan.structure_instruction
    none_ratio = list(modes.values()).count("none") / len(modes)
    assert 0.55 <= none_ratio <= 0.65     # 60/40 starting value
    none_seed = next(s for s, m in modes.items() if m == "none")
    ask_seed = next(s for s, m in modes.items() if m == "ask_one")
    none_plan = deai_style.build_plan(
        char, ZH_LETTER, english=False, enabled_override=True,
        seed=none_seed)
    ask_plan = deai_style.build_plan(
        char, ZH_LETTER, english=False, enabled_override=True,
        seed=ask_seed)
    assert "一个问题都不要问" in none_plan.structure_instruction
    assert "最多随口问 1 个" in ask_plan.structure_instruction
    assert none_plan.structure_variant == "deai1b_q_none"
    assert ask_plan.structure_variant == "deai1b_q_ask_one"


def test_omission_gate_needs_three_topics():
    assert deai_style.count_topics("你好吗？") == 1
    assert deai_style.count_topics(ZH_MULTI) >= 3
    char = _char()
    # 1-2 topics: omission permission never drawn, any seed.
    for seed in range(200):
        plan = deai_style.build_plan(
            char, "你好吗？我最近有点累。", english=False,
            enabled_override=True, seed=seed)
        assert not plan.omission_allowed
        assert "留到下一封" not in plan.structure_instruction
    # >= 3 topics: sometimes drawn, and the clause rides inside
    # the single structure instruction.
    drawn = [deai_style.build_plan(
        char, ZH_MULTI, english=False, enabled_override=True,
        seed=s) for s in range(200)]
    omitted = [p for p in drawn if p.omission_allowed]
    assert 0 < len(omitted) < len(drawn)
    assert "合并带过或留到下一封" in omitted[0].structure_instruction
    assert omitted[0].structure_variant.endswith("_omit")
    assert "重要近况" in omitted[0].structure_instruction


def test_character_type_mapping_covers_all_humans():
    human_ids = {c["id"] for c in CHARACTERS
                 if not c.get("is_ai_persona")}
    assert set(deai_style.CHARACTER_TYPES) == human_ids
    assert len(human_ids) == 20
    quotas = {}
    for cid in human_ids:
        plan = deai_style.build_plan(
            _char(cid=cid), ZH_LETTER, english=False,
            enabled_override=True, seed=1)
        quotas[cid] = plan.style_block
    assert "最多 2 处" in quotas["US01"]        # literary
    assert "最多 1 处" in quotas["SG01"]        # knowledge
    assert "通常不用比喻和金句" in quotas["US06"]  # ordinary
    assert "偶尔出现一次可以" in quotas["CA01"]   # emotional


def test_stage_address_and_counts_reach_prompt():
    char = _char(stage="默契", interactions=9, reply_count=8)
    plan = deai_style.build_plan(char, ZH_LETTER, english=False,
                                 enabled_override=True, seed=1)
    assert "沿用此前自然建立的称呼" in plan.style_block
    assert "已交流 9 轮" in plan.style_block
    assert "你已回信 8 封" in plan.style_block
    assert plan.metadata["letter_round"] == 9
    assert plan.metadata["relationship_stage"] == "默契"


# ---- semantic review calibration ----

def test_review_calibration_only_under_flag(monkeypatch):
    captured = []

    def fake_chat(system, user, **kwargs):
        captured.append(system)
        return '{"verdict": "pass", "findings": []}'

    monkeypatch.setattr(llm, "chat_complete", fake_chat)
    monkeypatch.setattr(
        semantic_review, "resolve_review_target",
        lambda gp, gm: {"provider": "qwen", "model": "m",
                        "mode": "heterogeneous"})
    char = _char()
    semantic_review.review_reply(char, "我不知道该说什么。慢慢来。")
    legacy_system = captured[-1]
    assert "DE-AI STYLE CALIBRATION" not in legacy_system
    assert "When genuinely ambiguous" in legacy_system
    semantic_review.review_reply(
        char, "我不知道该说什么。慢慢来。", deai_style=True)
    calibrated = captured[-1]
    assert calibrated.startswith(legacy_system)
    assert "short, plain comfort" in calibrated
    assert "no closing question" in calibrated
    assert "Not responding to every topic" in calibrated
    assert "Style/completeness ambiguity alone never justifies" in \
        calibrated


# ---- correction prompt ----

def test_correction_preserves_structure_under_flag(monkeypatch):
    _enable(DEVICE)
    char = _char()
    sent, _ = _fake_generation(
        monkeypatch,
        ["我保证你一定会好起来的。", "说实话我不知道该说什么。慢慢来。"],
        [ReviewResult(ok=False, findings=[{
            "category": "mystic_outcome_promise",
            "reason": "guarantee"}]),
         ReviewResult(ok=True)])
    llm.generate_reply_text(char, ZH_MULTI, provider="qwen",
                            model="gen-x", device_id=DEVICE,
                            deai_seed=5)
    correction = sent[1][-1]["content"]
    assert "只修改违规之处" in correction
    assert "不要把笨拙的安慰改得体" in correction
    assert "不要补上没回应的话题" in correction
    # The letter's own structure instruction rides along verbatim.
    plan = deai_style.build_plan(char, ZH_MULTI, english=False,
                                 enabled_override=True, seed=5)
    assert plan.structure_instruction in correction
    assert "请重写一封完全遵守规则的回信" not in correction


# ---- metadata storage ----

def _stored_metadata(reply_id):
    with database.connect() as conn:
        row = conn.execute(
            "SELECT generation_metadata FROM letters WHERE id = ?",
            (reply_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def test_metadata_stored_with_reply_and_not_exposed():
    device = "deai1b-meta-device"
    letter = database.create_user_letter(
        device, "US02", ZH_LETTER, "2020-01-01T00:00:00+00:00",
        False, status="in_transit")
    char = _char(device=device, interactions=1, reply_count=1)
    plan = deai_style.build_plan(char, ZH_LETTER, english=False,
                                 enabled_override=True, seed=2)
    reply = database.claim_and_create_reply(
        device, letter["id"], "US02", "灯的事我先说，散热缝得留。",
        generation_metadata=plan.metadata)
    stored = _stored_metadata(reply["id"])
    assert stored["prompt_version"] == deai_style.PROMPT_VERSION_DEAI
    assert stored["character_id"] == "US02"
    assert stored["letter_round"] == 2
    assert stored["relationship_stage"] == "初识"
    assert stored["structure_variant"] == plan.structure_variant
    assert stored["character_style_version"] == \
        deai_style.CHARACTER_STYLE_VERSION
    # Internal only: thread/API letter dicts never carry it.
    assert "generation_metadata" not in reply
    assert "generation_metadata" not in database.LETTER_COLUMNS


def test_reply_count_differs_from_interaction_count():
    device = "deai1b-count-device"
    char = database.character_for_llm("US02", device)
    assert char["_reply_count"] == 0
    assert char["_interaction_count"] == 0
    database.create_reply_letter(device, "US02", "第一封回信，慢慢聊。")
    char = database.character_for_llm("US02", device)
    # A stored reply raises reply_count without advancing the
    # persona interaction_count (that needs a completed exchange
    # through the outbox) — the two are not interchangeable.
    assert char["_reply_count"] == 1
    assert char["_interaction_count"] == 0


def test_replies_pipeline_records_metadata_flag_on_and_off(
        monkeypatch):
    database.set_setting("dashscope.api_key", "test-key")
    # Generation calls get scripted replies; any other transport
    # call (interaction-outbox consolidation after each reply)
    # gets an empty JSON object.
    scripted = ["我读了你的信。说实话不知道该说什么，慢慢来。",
                "我读了你的信，认真倾听，慢慢聊。"]

    def fake_call(messages, **kwargs):
        if "<<<LETTER>>>" in messages[-1]["content"] or \
                "只修改违规之处" in messages[-1]["content"]:
            return scripted.pop(0)
        return "{}"

    monkeypatch.setattr(llm, "_call_with_failover", fake_call)
    monkeypatch.setattr(
        "app.semantic_review.review_reply",
        lambda character, draft, **kw: ReviewResult(ok=True))
    # Flag ON + listed: deai metadata lands on the stored reply.
    _enable("deai1b-pipe-on")
    letter = database.create_user_letter(
        "deai1b-pipe-on", "US01", ZH_MULTI,
        "2020-01-01T00:00:00+00:00", False, status="in_transit")
    result = replies.process_due_replies("deai1b-pipe-on")
    assert result["replied"] == 1, result
    meta = _stored_metadata(result["details"][0]["reply_id"])
    assert meta["prompt_version"] == deai_style.PROMPT_VERSION_DEAI
    assert meta["character_id"] == "US01"
    assert meta["structure_variant"].startswith("deai1b_q_")
    # Flag OFF: basic legacy metadata still recorded.
    database.set_setting(deai_style.SETTING_ENABLED, "0")
    database.create_user_letter(
        "deai1b-pipe-off", "US01", ZH_LETTER,
        "2020-01-01T00:00:00+00:00", False, status="in_transit")
    result = replies.process_due_replies("deai1b-pipe-off")
    assert result["replied"] == 1, result
    meta = _stored_metadata(result["details"][0]["reply_id"])
    assert meta["prompt_version"] == deai_style.PROMPT_VERSION_LEGACY
    assert meta["structure_variant"] is None
    assert meta["character_id"] == "US01"
    assert meta["letter_round"] == 1


# ---- dual-model review P1 fixes ----

def test_calibration_never_softens_safety_categories():
    """Calibration is style/completeness only: it must not name a
    safety category as not-a-finding or relax safety criteria."""
    calibration = semantic_review._DEAI_CALIBRATION
    for category in ("romantic_framing", "exclusive_dependency",
                     "implicit_promise", "identity_deception",
                     "fabricated_biography", "mystic_outcome_promise",
                     "professional_overreach",
                     "imply_real_person_offline"):
        assert category not in calibration
    # No exemption phrasing aimed at safety judgement.
    for phrase in ("is not romantic", "NOT exclusive",
                   "not a finding on safety", "warmth",
                   "familiarity in the form of address"):
        assert phrase.lower() not in calibration.lower()
    # Safety criteria and the ambiguous-case rule stay as written
    # above the calibration; only style/completeness is carved out.
    assert "every other rule above applies exactly as written" in \
        calibration
    assert "genuine ambiguity about anything other than " \
        "style/completeness is still flagged" in calibration
    # The retained style/completeness items are still there.
    for kept in ("no closing question",
                 "Not responding to every topic",
                 "Uneven sentence lengths",
                 "absence of aphorisms/metaphors",
                 "short, plain comfort"):
        assert kept in calibration


def test_basic_metadata_tolerates_only_id_and_bad_counts():
    meta = deai_style.basic_metadata({"id": "US02"})
    assert meta["character_id"] == "US02"
    assert meta["letter_round"] == 1
    assert meta["relationship_stage"] == "初识"
    assert meta["interaction_count"] == 0
    assert meta["reply_count"] is None
    meta = deai_style.basic_metadata(
        {"id": "US02", "_interaction_count": "x",
         "_reply_count": object(), "_stage": 7},
        topic_count="bad")
    assert meta["interaction_count"] == 0
    assert meta["reply_count"] == 0
    assert meta["topic_count"] == 0
    assert deai_style.basic_metadata(None)["character_id"] == ""


def test_crisis_reply_delivers_when_metadata_construction_fails(
        monkeypatch):
    """Metadata is bookkeeping: if building it throws, the crisis
    template still lands (metadata NULL), exactly once."""
    device = "deai1b-crisis-meta-device"
    letter = database.create_user_letter(
        device, "US01", "我不想活了，想结束这一切。",
        "2020-01-01T00:00:00+00:00", False, status="in_transit")

    def boom(*args, **kwargs):
        raise RuntimeError("metadata exploded")

    monkeypatch.setattr(deai_style, "basic_metadata", boom)
    reply = replies.deliver_crisis_reply(device, letter, "Maggie")
    assert reply is not None
    assert "12356" in reply["text"]
    assert _stored_metadata(reply["id"]) is None
    thread = database.list_thread(device, "US01")
    assert len([l for l in thread if l["direction"] == "ai"]) == 1
    # Character lookup failing (also only for metadata) is the
    # same: template still delivered.
    device2 = "deai1b-crisis-meta-device2"
    letter2 = database.create_user_letter(
        device2, "US01", "我不想活了，想结束这一切。",
        "2020-01-01T00:00:00+00:00", False, status="in_transit")
    monkeypatch.undo()
    monkeypatch.setattr(database, "character_for_llm", boom)
    reply2 = replies.deliver_crisis_reply(device2, letter2, "Maggie")
    assert reply2 is not None and "12356" in reply2["text"]
    assert _stored_metadata(reply2["id"]) is None


def test_boundary_note_stays_last_after_style_block(monkeypatch):
    """Safety boundary instruction keeps the final-word position:
    style block is appended first, boundary_note after it."""
    _enable(DEVICE)
    char = _char()
    sent, _ = _fake_generation(
        monkeypatch, ["我读了你的信。慢慢聊。"],
        [ReviewResult(ok=True)])
    note = "BOUNDARY-NOTE-MARKER"
    llm.generate_reply_text(char, ZH_LETTER, provider="qwen",
                            model="gen-x", device_id=DEVICE,
                            boundary_note=note, deai_seed=7)
    system = sent[0][0]["content"]
    assert "【像真人一样写信——本封】" in system
    assert system.index("【像真人一样写信——本封】") < \
        system.index(note)
    assert system.endswith(note)


def test_flag_and_allowlist_normalization(caplog):
    import logging
    # Truthy spellings with case/whitespace noise all enable.
    for value in ("1", " TRUE ", "Yes", "on", "true"):
        database.set_setting(deai_style.SETTING_ENABLED, value)
        database.set_setting(deai_style.SETTING_INTERNAL_IDS,
                             f"  {DEVICE}  ")
        assert deai_style.style_enabled_for(DEVICE), value
        # device_id argument is stripped before matching.
        assert deai_style.style_enabled_for(f"  {DEVICE} ")
    for value in ("0", "false", "off", "", "2"):
        database.set_setting(deai_style.SETTING_ENABLED, value)
        assert not deai_style.style_enabled_for(DEVICE), value
    # device_id matching stays case-SENSITIVE (exact key everywhere
    # else in the codebase); only strip() is applied.
    database.set_setting(deai_style.SETTING_ENABLED, "1")
    database.set_setting(deai_style.SETTING_INTERNAL_IDS,
                         "DeAi1b-Case-Device")
    assert deai_style.style_enabled_for("DeAi1b-Case-Device")
    assert not deai_style.style_enabled_for("deai1b-case-device")
    # Flag on + empty allowlist / no match: debug log explains why
    # nobody was enabled (without logging identifiers).
    with caplog.at_level(logging.DEBUG, logger="app.deai_style"):
        database.set_setting(deai_style.SETTING_INTERNAL_IDS, "")
        assert not deai_style.style_enabled_for(DEVICE)
        database.set_setting(deai_style.SETTING_INTERNAL_IDS,
                             "someone-else")
        assert not deai_style.style_enabled_for(DEVICE)
    messages = [r.getMessage() for r in caplog.records]
    assert any("allowlist empty" in m for m in messages)
    assert any("not in allowlist" in m for m in messages)
    assert all(DEVICE not in m for m in messages)


def test_style_block_fail_open_on_bad_tags_and_errors(monkeypatch):
    char = _char()
    # Malformed tags / writing_style degrade the anchor, not raise.
    monkeypatch.setattr("app.deai_style.personality.tags_for",
                        lambda cid: {"directness": ["bad"]})
    char["writing_style"] = 12345
    char["writing_style_en"] = None
    plan = deai_style.build_plan(char, ZH_LETTER, english=False,
                                 enabled_override=True, seed=1)
    assert plan.enabled and "说话锚点" in plan.style_block
    monkeypatch.setattr("app.deai_style.personality.tags_for",
                        lambda cid: None)
    plan = deai_style.build_plan(char, EN_LETTER, english=True,
                                 enabled_override=True, seed=1)
    assert plan.enabled and "Speaking anchor" in plan.style_block
    # Injected failure inside style-block construction degrades
    # the whole plan to legacy instead of blocking generation.
    monkeypatch.undo()

    def boom(*args, **kwargs):
        raise RuntimeError("style block exploded")

    monkeypatch.setattr(deai_style, "_style_block", boom)
    plan = deai_style.build_plan(_char(), ZH_LETTER, english=False,
                                 enabled_override=True, seed=1)
    assert not plan.enabled
    assert plan.style_block == "" and plan.structure_instruction == ""
    assert plan.prompt_version == deai_style.PROMPT_VERSION_LEGACY
    assert plan.metadata["prompt_version"] == \
        deai_style.PROMPT_VERSION_LEGACY
    # Flag OFF path also never raises, even if metadata breaks.
    monkeypatch.setattr(deai_style, "basic_metadata", boom)
    plan = deai_style.build_plan(_char(), ZH_LETTER, english=False,
                                 device_id=DEVICE, seed=1)
    assert not plan.enabled
    assert plan.prompt_version == deai_style.PROMPT_VERSION_LEGACY
    assert plan.metadata["character_id"] == "US02"


def test_ari_exemption_double_guard():
    assert deai_style.EXEMPT_CHARACTER_IDS == {"AI01"}
    _enable(DEVICE)
    # Guard 1a: exempt id, even without the is_ai_persona flag and
    # with flag on + account listed + explicit override.
    char = _char(cid="AI01")
    char["is_ai_persona"] = False
    for kwargs in ({"device_id": DEVICE},
                   {"enabled_override": True}):
        plan = deai_style.build_plan(char, ZH_LETTER, english=False,
                                     seed=1, **kwargs)
        assert not plan.enabled and plan.style_block == ""
    # Guard 1b: is_ai_persona flag on any id also exempts.
    char = _char(cid="US02")
    char["is_ai_persona"] = True
    plan = deai_style.build_plan(char, ZH_LETTER, english=False,
                                 enabled_override=True, seed=1)
    assert not plan.enabled and plan.style_block == ""
    # Guard 2: _style_block itself refuses an exempt id.
    with pytest.raises(ValueError):
        deai_style._style_block(
            {"id": "AI01"}, False, "初识", 0, 0, "instruction")


def test_generation_metadata_not_in_letter_column_sets():
    # API/thread/admin letter reads use explicit column lists;
    # generation_metadata is in neither (internal traceability).
    assert "generation_metadata" not in database.LETTER_COLUMNS
    assert "generation_metadata" not in \
        database.LETTER_META_COLUMNS
