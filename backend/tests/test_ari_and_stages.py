"""Ari (AI01) adaptation + relationship depth gate + memory honesty."""
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-ari-test-")
os.environ["JWT_SECRET"] = "test-secret"

from app import database, evolution, llm  # noqa: E402
from app.characters import CHARACTERS, public_character  # noqa: E402
from app.context import build_reply_context  # noqa: E402

database.init_db()


def test_ari_seed_and_db():
    ari = [c for c in CHARACTERS if c["id"] == "AI01"][0]
    assert ari["is_ai_persona"] is True and ari["age"] is None
    assert ari["gender"] == "none" and ari["photo_status"] == "pending"
    row = database.get_character("AI01")
    assert row["is_ai_persona"] is True and row["age"] is None
    pub = public_character(row)
    assert pub["is_ai_persona"] is True and pub["age"] is None
    assert pub["ai_label"] == "AI 数字知己"
    assert len(pub["photos"]) >= 1  # single/placeholder, no empty carousel
    humans = [c for c in CHARACTERS if c["id"] != "AI01"]
    assert all(not c["is_ai_persona"] and c["age"] for c in humans)


def test_ari_context_no_age():
    # Character setting lives only in the system prompt now (context
    # dedup); Ari must never render an age there either.
    ari_prompt = llm.build_system_prompt(database.get_character("AI01"), "zh-Hans")
    assert "None 岁" not in ari_prompt and "0 岁" not in ari_prompt
    assert "AI 数字知己" in ari_prompt and "不编造" in ari_prompt
    human_prompt = llm.build_system_prompt(database.get_character("US01"), "zh-Hans")
    assert "34 岁" in human_prompt
    ctx = build_reply_context("ari-device-1", "AI01")
    assert "None 岁" not in ctx and "0 岁" not in ctx


def test_ari_prompt_memory_honesty():
    prompt = llm.ARI_SYSTEM_PROMPT
    assert "记忆诚实" in prompt
    assert "不得声称记得你无法访问的历史" in prompt
    assert "查看、修改相关记忆" in prompt
    assert "停止使用相关记忆" in prompt
    assert "{age}" not in prompt
    ari = database.get_character("AI01")
    assert "记忆诚实" in ari["boundaries"]


def test_stage_depth_gate():
    # Count-only reference table unchanged.
    assert evolution.stage_for(15) == "知己"
    # Production gate: many short daily letters never pass 熟悉.
    assert evolution.stage_for(15, depth=0) == "熟悉"
    assert evolution.stage_for(7, depth=1) == "熟悉"
    assert evolution.stage_for(7, depth=2) == "默契"
    assert evolution.stage_for(15, depth=2) == "默契"
    assert evolution.stage_for(15, depth=3) == "知己"


def test_depth_score_signals():
    device_id = "ari-device-depth"
    for i in range(8):
        database.create_user_letter(device_id, "US01", "今天天气不错。", "2999-01-01", False)
    assert evolution.depth_score(device_id, "US01") == 0
    deep = ("说实话我最近工作很累，同事和老板的事让我睡不好，"
            "我担心父母身体，也想起小时候的事，将来想换个活法，"
            "朋友都说我太孤独了，房租和工资也让我焦虑。") * 8
    for i in range(8):
        database.create_user_letter(device_id, "UK01", deep, "2999-01-01", False)
    assert evolution.depth_score(device_id, "UK01") >= 3
