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
