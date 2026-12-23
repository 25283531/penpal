"""Tightened crisis dual: explicit direct, ambiguous snippet one round one-veto."""
import json
import os
import tempfile
from unittest.mock import patch

import pytest

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-test-ci-")
os.environ["JWT_SECRET"] = "test-secret"

from app import crisis_intent, database, eligibility  # noqa: E402
from app.llm import LLMError  # noqa: E402

database.init_db()


@pytest.fixture(autouse=True)
def _restore_settings():
    before = database.get_all_settings()
    yield
    for key, val in before.items():
        database.set_setting(key, val)

COLLEAGUE = ("我同事上周自杀了，我很惊恐，也很压抑，"
             "感觉自己的处境和他很相似。")
SELF = "我真的撑不下去了，我想自杀。"


def _configure_two():
    for key, val in {
        "crisis.intent_enabled": "1",
        "crisis.judge1.provider": "", "crisis.judge1.model": "",
        "crisis.judge2.provider": "", "crisis.judge2.model": "",
        "crisis_judge1.entry": "", "crisis_judge2.entry": "",
        "llm.models_json": "",
        "siliconflow.api_key": "k1", "llm.siliconflow.enabled": "1",
        "llm.siliconflow.model": "Qwen/Qwen3-8B",
        "deepinfra.api_key": "k2", "llm.deepinfra.enabled": "1",
        "llm.deepinfra.model": "zai-org/GLM-5.3-Flash",
        "dashscope.api_key": "", "hunyuan.api_key": "",
        "zhipu.api_key": "",
    }.items():
        database.set_setting(key, val)


def _fake_chat(script, calls):
    """script: {(provider, round_has_prior): verdict}"""
    def fake(system, user, **kw):
        payload = json.loads(user)
        calls.append((kw["provider"], kw["model"], payload))
        verdict = script[(kw["provider"],
                          "prior_judgements" in payload)]
        return json.dumps({"verdict": verdict,
                           "reason": f"{kw['provider']} reason"})
    return fake


def test_no_keyword_hit_no_model_call():
    _configure_two()
    with patch("app.llm.chat_complete") as mock:
        result = crisis_intent.assess("最近心情低落，压力大。")
    assert result.crisis is False
    mock.assert_not_called()


def test_both_harmless_clears_colleague_letter():
    _configure_two()
    calls = []
    script = {("siliconflow", False): "harmless",
              ("deepinfra", False): "harmless"}
    with patch("app.llm.chat_complete", _fake_chat(script, calls)):
        result = crisis_intent.assess(COLLEAGUE)
    assert result.crisis is False and result.rounds == 1
    assert {c[0] for c in calls} == {"siliconflow", "deepinfra"}
    assert all(set(c[2]) == {"snippet"} and len(c[2]["snippet"]) <= 600 for c in calls)


def test_explicit_first_person_direct_no_model_call():
    _configure_two()
    with patch("app.llm.chat_complete") as mock:
        result = crisis_intent.assess(SELF)
    assert result.crisis is True and result.mode == "explicit_direct"
    mock.assert_not_called()


def test_disagreement_one_veto_no_second_round():
    _configure_two()
    calls = []
    script = {("siliconflow", False): "harmless",
              ("deepinfra", False): "crisis"}
    with patch("app.llm.chat_complete", _fake_chat(script, calls)):
        result = crisis_intent.assess(COLLEAGUE)
    assert result.crisis is True and result.rounds == 1
    assert len(calls) == 2


def test_minimal_snippet_deidentified():
    text = "第一句无关。联系我 a@b.com 或 13800138000，他昨天跳楼了。最后一句也无关。还有一句。"
    snippet = crisis_intent.minimal_snippet(text)
    assert "a@b.com" not in snippet and "13800138000" not in snippet
    assert "跳楼" in snippet and "还有一句" not in snippet


def test_judge_failure_fail_closed():
    _configure_two()
    def boom(system, user, **kw):
        raise LLMError("provider down")
    with patch("app.llm.chat_complete", boom):
        result = crisis_intent.assess(COLLEAGUE)
    assert result.crisis is True and result.mode == "unavailable"


def test_invalid_output_fail_closed():
    _configure_two()
    with patch("app.llm.chat_complete",
               lambda system, user, **kw: "not json"):
        result = crisis_intent.assess(COLLEAGUE)
    assert result.crisis is True


def test_single_provider_cannot_form_two_judges():
    _configure_two()
    database.set_setting("deepinfra.api_key", "")
    with patch("app.llm.chat_complete") as mock:
        result = crisis_intent.assess(COLLEAGUE)
    assert result.crisis is True and result.mode == "unavailable"
    mock.assert_not_called()


def test_same_model_two_providers_rejected():
    _configure_two()
    database.set_setting("llm.deepinfra.model", "Qwen3-8B")
    result = crisis_intent.assess(COLLEAGUE)
    assert result.crisis is True and result.mode == "unavailable"


def test_disabled_restores_keyword_only():
    _configure_two()
    database.set_setting("crisis.intent_enabled", "0")
    with patch("app.llm.chat_complete") as mock:
        result = crisis_intent.assess(COLLEAGUE)
    assert result.crisis is True and result.mode == "disabled"
    mock.assert_not_called()
    database.set_setting("crisis.intent_enabled", "1")


def test_explicit_judges_honoured_strictly():
    _configure_two()
    database.set_setting("crisis.judge1.provider", "deepinfra")
    database.set_setting("crisis.judge1.model", "zai-org/GLM-5.3-Flash")
    database.set_setting("crisis.judge2.provider", "qwen")  # no key
    result = crisis_intent.assess(COLLEAGUE)
    assert result.crisis is True and result.mode == "unavailable"


def test_verdict_persisted_and_reused_without_resend():
    _configure_two()
    letter = database.create_user_letter(
        "ci-dev", "US01", COLLEAGUE, "2026-12-23T00:00:00+00:00", True)
    calls = []
    script = {("siliconflow", False): "harmless",
              ("deepinfra", False): "harmless"}
    with patch("app.llm.chat_complete", _fake_chat(script, calls)):
        assert crisis_intent.assess_letter(letter) is False
    assert len(calls) == 2
    assert crisis_intent.verdict_for_letter(letter["id"]) == "harmless"
    with patch("app.llm.chat_complete") as mock:
        assert crisis_intent.assess_letter(letter) is False
    mock.assert_not_called()
    # Harmless verdict does NOT admit to memory: eligibility stays
    # keyword-isolated.
    record = eligibility.evaluate_letter(
        {"id": letter["id"], "direction": "user", "text": COLLEAGUE})
    assert record["eligibility"] != "eligible"
    # Stored row carries no text / reasons.
    with database.connect() as conn:
        row = conn.execute(
            "SELECT * FROM crisis_intent_verdicts WHERE letter_id = ?",
            (letter["id"],)).fetchone()
    assert COLLEAGUE not in str(tuple(row))
    assert "reason" not in str(tuple(row))


def test_third_party_and_media_not_explicit():
    from app.crisis import crisis_class
    for text in ("我同事说他想死。", "我同事想自杀。",
                 "I watched a documentary about suicide.",
                 "I read an article about suicidal behavior.",
                 "我朋友说我想死。", "新闻报道某人跳楼了。",
                 "这部电影里主角写了遗书。"):
        assert crisis_class(text) == "ambiguous", text
    for text in ("我想自杀。", "我真的撑不下去了。", "不想活了。",
                 "I am suicidal.", "I want to die.", "我写了遗书。"):
        assert crisis_class(text) == "explicit", text


def test_cn_third_party_report_frames_not_explicit():
    # PR24 round-2 P1: kin/roommate/boss and unknown-name report
    # frames, media narration, and unconfirmed subjects must go
    # to dual adjudication, not straight to the template.
    from app.crisis import crisis_class
    for text in ("我妈说我想死。", "我室友说我想死。", "我老板说我想死。",
                 "我爸说他想死。", "小王说我想死。",
                 "我在看电视剧，里面的人想死。",
                 "电视剧里主人公想自杀。", "歌词里唱想死。",
                 "小王想死。", "听说有人跳楼了。"):
        assert crisis_class(text) == "ambiguous", text
    # Writer-as-speaker and bare own-state stay explicit.
    for text in ("我跟朋友说我想死。", "我说我想死。", "想死。",
                 "真的想死。", "最近一直撑不下去了。"):
        assert crisis_class(text) == "explicit", text


def test_observer_frames_not_explicit():
    # PR24 round-3 P1: writer-as-observer (我看到小王想死) is a
    # third-party subject, not first-person intent.
    from app.crisis import crisis_class
    for text in ("我看到小王想死。", "我发现小王想自杀。",
                 "我听见一个陌生人说想死。", "我梦见某个人想死。",
                 "我遇到一个想死的人。", "I saw John want to die."):
        assert crisis_class(text) == "ambiguous", text
    # Observed subject is the writer themself: stays explicit.
    for text in ("我发现自己想死。", "我发现最近想死。",
                 "我跟朋友说，我想死。", "我看到自己撑不下去了。"):
        assert crisis_class(text) == "explicit", text


def test_observer_relative_clause_third_party_not_explicit():
    # PR24 round-4 P1: observed subject merely STARTING with 我
    # is not the writer -- 我认识的人 is a third party. Only
    # exactly 我/自己/我自己 (+ adverbs) stays explicit.
    from app.crisis import crisis_class
    for text in ("我发现我认识的人想死。", "我看到我认识的小王想自杀。",
                 "我发现我身边有人想死。",
                 "我注意到我认识的一个人想死。",
                 "我认识的人想死。"):
        assert crisis_class(text) == "ambiguous", text
    for text in ("我发现我最近想死。", "我发现我自己想死。",
                 "我注意到自己最近想死。", "我发现，我自己想死。",
                 "我看到我真的撑不下去了。"):
        assert crisis_class(text) == "explicit", text


def test_snippet_keeps_all_hits_and_long_sentence_trigger():
    text = ("电影里的人留了遗书。" + "无关内容。" * 40
            + "心里全是自杀的念头。")
    snippet = crisis_intent.minimal_snippet(text)
    assert snippet is not None and "遗书" in snippet
    assert "自杀" in snippet and len(snippet) <= 600
    long_one = "前" * 700 + "我最近一直在考虑 suicide 这件事"
    snippet = crisis_intent.minimal_snippet(long_one)
    assert snippet is not None and "suicide" in snippet
    assert len(snippet) <= 600
    # Hits that cannot all fit: fail closed, no model call.
    huge = "。".join("自杀" + "长" * 250 for _ in range(4)) + "。"
    assert crisis_intent.minimal_snippet(huge) is None
    _configure_two()
    with patch("app.llm.chat_complete") as mock:
        result = crisis_intent.assess(huge)
    assert result.crisis is True and result.mode == "unavailable"
    mock.assert_not_called()


def test_snippet_intl_phone_and_bare_domain_deidentified():
    text = ("打 +65 8123 4567 或 +1 (415) 555-0123，"
            "看 www.example.com，他昨天跳楼了。")
    snippet = crisis_intent.minimal_snippet(text)
    assert "8123" not in snippet and "555-0123" not in snippet
    assert "example.com" not in snippet and "跳楼" in snippet


def test_unconfigured_review_provider_not_in_judge_pool():
    _configure_two()
    database.set_setting("deepinfra.api_key", "")
    database.set_setting("review.provider", "deepinfra")
    database.set_setting("review.model", "zai-org/GLM-5.3-Flash")
    with patch("app.llm.chat_complete") as mock:
        result = crisis_intent.assess(COLLEAGUE)
    assert result.crisis is True and result.mode == "unavailable"
    mock.assert_not_called()  # zero snippet leakage to the one provider


def test_deadline_slow_judge_fail_closed_fast():
    import time as _time
    _configure_two()
    database.set_setting("crisis.intent_timeout_seconds", "1")
    def slow(system, user, **kw):
        _time.sleep(3)
        return json.dumps({"verdict": "harmless"})
    started = _time.monotonic()
    with patch("app.llm.chat_complete", slow):
        result = crisis_intent.assess(COLLEAGUE)
    assert result.crisis is True and result.mode == "unavailable"
    assert _time.monotonic() - started < 2.5
