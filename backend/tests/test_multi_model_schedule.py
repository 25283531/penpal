"""Multi-model registry + busy/idle schedule (2026-12-22):
one provider, many models; idle-only generation defers to the
Beijing idle window instead of rerouting; crisis bypasses."""
import json
import os
import tempfile
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-mm-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import (  # noqa: E402
    admin, database, embeddings, llm, model_registry, replies,
    semantic_review)

database.init_db()

KEYS = {"qwen": "dashscope.api_key", "hunyuan": "hunyuan.api_key",
        "siliconflow": "siliconflow.api_key", "zhipu": "zhipu.api_key",
        "deepinfra": "deepinfra.api_key"}


@pytest.fixture(autouse=True)
def _reset():
    yield
    # Shared-DB suite: remove this file's queued letters so later
    # scheduler tests don't see them as due backlog.
    with database.connect() as conn:
        conn.execute(
            "DELETE FROM letters WHERE device_id LIKE 'mm-%'")
        conn.commit()
    for key in KEYS.values():
        database.set_setting(key, "")
    for key, value in (
            ("llm.models_json", ""), ("generation.entry", ""),
            ("review.entry", ""), ("embedding.entry", ""),
            ("rerank.entry", ""), ("review.enabled", "1"),
            ("review.provider", ""), ("review.model", ""),
            ("embedding.enabled", "1"), ("embedding.provider", ""),
            ("embedding.model", ""), ("llm.default_provider", "qwen"),
            ("llm.idle_batch_limit", "20")):
        database.set_setting(key, value)


def _configure(*provider_ids):
    for pid, key in KEYS.items():
        database.set_setting(key, "test-key" if pid in provider_ids else "")
        database.set_setting(f"llm.{pid}.enabled", "1")


def _set_entries(entries):
    database.set_setting(
        "llm.models_json",
        json.dumps(model_registry.validate_entries(entries)))


IDLE_ONLY = [{
    "id": "sf-cheap", "provider": "siliconflow",
    "model": "deepseek-ai/DeepSeek-V4.1-Flash", "kind": "chat",
    "busy_enabled": False, "idle_enabled": True,
    "idle_start": "02:00", "idle_end": "08:00"}]


def test_validate_entries_rejects_bad_input():
    for bad in ('not json', '{"a":1}',
                [{"provider": "nope", "model": "m"}],
                [{"provider": "qwen", "model": "m", "kind": "audio"}],
                [{"provider": "qwen", "model": "m",
                  "busy_enabled": False, "idle_enabled": False}],
                [{"provider": "qwen", "model": "m",
                  "idle_start": "25:00"}],
                [{"id": "x", "provider": "qwen", "model": "m"},
                 {"id": "x", "provider": "qwen", "model": "n"}]):
        with pytest.raises(model_registry.RegistryError):
            model_registry.validate_entries(bad)


def test_same_provider_many_models_and_kinds():
    entries = model_registry.validate_entries([
        {"id": "di-gen", "provider": "deepinfra", "model": "A",
         "kind": "chat"},
        {"id": "di-review", "provider": "deepinfra", "model": "B",
         "kind": "chat"},
        {"id": "di-emb", "provider": "deepinfra", "model": "C",
         "kind": "embedding"},
        {"id": "di-rerank", "provider": "deepinfra", "model": "D",
         "kind": "rerank"},
    ])
    assert [e["id"] for e in entries] == [
        "di-gen", "di-review", "di-emb", "di-rerank"]


def test_idle_window_beijing_and_wrap():
    entry = model_registry.validate_entries(IDLE_ONLY)[0]
    # 18:30 UTC = 02:30 Beijing -> idle, available.
    assert model_registry.is_available(
        entry, datetime(2026, 12, 22, 18, 30, tzinfo=timezone.utc))
    # 04:00 UTC = 12:00 Beijing -> busy, unavailable.
    noon_bj = datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc)
    assert not model_registry.is_available(entry, noon_bj)
    nxt = model_registry.next_available(entry, noon_bj)
    assert (nxt.hour, nxt.minute) == (2, 0)
    wrap = model_registry.validate_entries([{
        "id": "w", "provider": "qwen", "model": "m",
        "busy_enabled": False, "idle_enabled": True,
        "idle_start": "23:00", "idle_end": "06:00"}])[0]
    # 16:00 UTC = 00:00 Beijing -> inside wrapping idle window.
    assert model_registry.is_available(
        wrap, datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc))


def test_generation_entry_defers_outside_window_no_reroute():
    _configure("siliconflow", "deepinfra")
    _set_entries(IDLE_ONLY)
    database.set_setting("generation.entry", "sf-cheap")
    busy = datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc)
    with patch.object(model_registry, "is_available",
                      lambda e, now=None: False), \
            patch.object(llm, "_call_provider") as call:
        with pytest.raises(llm.LLMDeferred):
            llm.chat_complete("s", "u")
        call.assert_not_called()


def test_generation_entry_uses_entry_model_inside_window():
    _configure("deepinfra")
    _set_entries([{"id": "di-gen", "provider": "deepinfra",
                   "model": "cheap-model", "kind": "chat"}])
    database.set_setting("generation.entry", "di-gen")
    seen = {}

    def fake(provider_id, messages, max_tokens, temperature, **kw):
        seen.update(provider=provider_id, model=kw.get("model"))
        return "ok"

    with patch.object(llm, "_call_provider", fake):
        assert llm.chat_complete("s", "u") == "ok"
    assert seen == {"provider": "deepinfra", "model": "cheap-model"}


def test_broken_role_entry_fails_closed():
    _set_entries(IDLE_ONLY)
    database.set_setting("generation.entry", "missing")
    with pytest.raises(llm.LLMProviderError):
        llm.chat_complete("s", "u")
    database.set_setting("generation.entry", "")
    database.set_setting("review.entry", "sf-cheap")
    _configure("siliconflow")
    with patch.object(model_registry, "is_available",
                      lambda e, now=None: True):
        target = semantic_review.resolve_review_target("deepinfra", "X")
    assert target["provider"] == "siliconflow"


def test_review_and_embedding_entries():
    _configure("deepinfra", "siliconflow")
    _set_entries([
        {"id": "di-review", "provider": "deepinfra",
         "model": "zai-org/GLM-5.3-Flash", "kind": "chat"},
        {"id": "sf-emb", "provider": "siliconflow",
         "model": "BAAI/bge-m3", "kind": "embedding"},
    ])
    database.set_setting("review.entry", "di-review")
    target = semantic_review.resolve_review_target(
        "deepinfra", "deepseek-ai/DeepSeek-V4.1-Flash-1214")
    # Same provider as generation: explicitly degraded, counted.
    assert target["mode"] == "same_provider_diff_model"
    target = semantic_review.resolve_review_target("siliconflow", "X")
    assert target["mode"] == "heterogeneous"
    database.set_setting("embedding.entry", "sf-emb")
    emb = embeddings.resolve_embedding_target()
    assert (emb["provider"], emb["model"]) == (
        "siliconflow", "BAAI/bge-m3")


def test_admin_validates_models_json():
    cleaned = admin._validate_settings(
        {"llm.models_json": json.dumps(IDLE_ONLY),
         "generation.entry": "sf-cheap", "llm.idle_batch_limit": 5})
    assert json.loads(cleaned["llm.models_json"])[0]["id"] == "sf-cheap"
    assert cleaned["llm.idle_batch_limit"] == "5"
    with pytest.raises(Exception):
        admin._validate_settings({"llm.models_json": "[{bad"})


def test_reply_queues_on_schedule_and_crisis_bypasses():
    _configure("siliconflow")
    _set_entries(IDLE_ONLY)
    database.set_setting("generation.entry", "sf-cheap")
    device = "mm-device-1"
    # Delivered history first: the due letter below is not the
    # account's first, so no first-letter schedule exemption.
    database.create_user_letter(
        device, "UK01", "早先的一封信。",
        "2019-01-01T00:00:00+00:00", True)
    letter = database.create_user_letter(
        device, "US01", "你好，最近怎么样？",
        "2020-01-01T00:00:00+00:00", False, status="in_transit")
    with patch.object(model_registry, "is_available",
                      lambda e, now=None: False):
        result = replies.process_due_replies(device)
    assert result["queued"] == 1 and result["replied"] == 0
    assert result["details"][0]["code"] == "model_schedule_deferred"
    # Crisis letter: static template, schedule never consulted.
    database.create_user_letter(
        device, "US01", "我想自杀，不想活了",
        "2020-01-01T00:00:00+00:00", False, status="in_transit")
    with patch.object(model_registry, "is_available",
                      lambda e, now=None: False):
        result = replies.process_due_replies(device)
    codes = [d.get("code") for d in result["details"]]
    assert "crisis_referral" in codes


def _idle_only_limit(limit):
    _configure("siliconflow")
    _set_entries(IDLE_ONLY)
    database.set_setting("generation.entry", "sf-cheap")
    database.set_setting("llm.idle_batch_limit", str(limit))


PASS_JSON = '{"verdict": "pass", "findings": []}'
HIT_JSON = json.dumps({"verdict": "revise", "findings": [
    {"category": "romantic_framing", "reason": "implies romance"}]})
VALID_ZH = "我读了你的信，想起你说的近况，慢慢来就好。"
BANNED_ZH = "我爱你，我读了你的信。"


def _pipeline(gen_texts, review_texts, gen_calls):
    gen_iter, review_iter = iter(gen_texts), iter(review_texts)

    def fake(provider_id, messages, max_tokens, temperature, **kw):
        if "safety reviewer" in messages[0]["content"]:
            return next(review_iter)
        gen_calls.append(provider_id)
        return next(gen_iter)
    return fake


def _budget_setup(limit):
    _configure("siliconflow", "zhipu")
    _set_entries(IDLE_ONLY)
    database.set_setting("generation.entry", "sf-cheap")
    database.set_setting("llm.idle_batch_limit", str(limit))
    return patch.object(model_registry, "is_available",
                        lambda e, now=None: True)


def test_global_budget_counts_actual_calls_across_devices():
    # Reviewer P1: limit counts provider requests, not letters.
    # 2 devices x 3 letters, limit 2, review unavailable after
    # each generation: exactly 2 generation requests happen.
    with _budget_setup(2):
        database.set_setting("review.provider", "deepinfra")
        for device in ("mm-budget-a", "mm-budget-b"):
            for i in range(3):
                database.create_user_letter(
                    device, "US01", f"你好 {device} {i}",
                    "2020-01-01T00:00:00+00:00", False, status="in_transit")
        gen_calls = []
        fake = _pipeline([VALID_ZH] * 6, [], gen_calls)
        with patch.object(llm, "_call_provider", side_effect=fake):
            result = replies.process_all_due_replies()
    assert len(gen_calls) == 2
    assert result["error_counts"].get("idle_batch_limit", 0) >= 1


def test_budget_counts_correction_and_revision_calls():
    char = database.get_character("US01")
    with _budget_setup(10):
        # Hard-filter correction: banned, banned, valid = 3 calls.
        gen_calls, budget = [], {"limit": 10, "used": 0}
        fake = _pipeline([BANNED_ZH, BANNED_ZH, VALID_ZH],
                         [PASS_JSON], gen_calls)
        with patch.object(llm, "_call_provider", side_effect=fake):
            llm.generate_reply_text(char, "你好", call_budget=budget)
        assert len(gen_calls) == 3 and budget["used"] == 3
        # Semantic revision: draft + revised draft = 2 calls.
        gen_calls, budget = [], {"limit": 10, "used": 0}
        fake = _pipeline([VALID_ZH, VALID_ZH],
                         [HIT_JSON, PASS_JSON], gen_calls)
        with patch.object(llm, "_call_provider", side_effect=fake):
            llm.generate_reply_text(char, "你好", call_budget=budget)
        assert len(gen_calls) == 2 and budget["used"] == 2
        # Normal single generation = 1 call; review call not counted.
        gen_calls, budget = [], {"limit": 10, "used": 0}
        fake = _pipeline([VALID_ZH], [PASS_JSON], gen_calls)
        with patch.object(llm, "_call_provider", side_effect=fake):
            llm.generate_reply_text(char, "你好", call_budget=budget)
        assert len(gen_calls) == 1 and budget["used"] == 1


def test_budget_exhaustion_mid_letter_never_exceeds_cap():
    # Limit 2 but the letter needs a 3rd (correction) call: the
    # 3rd request must never reach the provider.
    char = database.get_character("US01")
    with _budget_setup(2):
        gen_calls, budget = [], {"limit": 2, "used": 0}
        fake = _pipeline([BANNED_ZH, BANNED_ZH, VALID_ZH],
                         [PASS_JSON], gen_calls)
        with patch.object(llm, "_call_provider", side_effect=fake):
            with pytest.raises(llm.LLMCallBudgetExhausted):
                llm.generate_reply_text(char, "你好", call_budget=budget)
        assert len(gen_calls) == 2 and budget["used"] == 2


def test_budget_not_consumed_without_provider_request():
    char = database.get_character("US01")
    # Deferred (outside window): no request, no budget.
    _idle_only_limit(5)
    budget = {"limit": 5, "used": 0}
    with patch.object(model_registry, "is_available",
                      lambda e, now=None: False), \
            patch.object(llm, "_call_provider") as call:
        with pytest.raises(llm.LLMDeferred):
            llm.generate_reply_text(char, "你好", call_budget=budget)
    call.assert_not_called()
    assert budget["used"] == 0
    # Broken entry: no request, no budget.
    database.set_setting("generation.entry", "missing")
    with patch.object(llm, "_call_provider") as call:
        with pytest.raises(llm.LLMProviderError):
            llm.generate_reply_text(char, "你好", call_budget=budget)
    call.assert_not_called()
    assert budget["used"] == 0


def test_budget_counts_review_rejected_calls():
    with _budget_setup(2):
        device = "mm-budget-rej"
        for i in range(2):
            database.create_user_letter(
                device, "US01", f"信 {i}", "2020-01-01T00:00:00+00:00",
                False, status="in_transit")
        gen_calls = []
        # Letter 1: draft + revision, both rejected = 2 calls,
        # budget spent; letter 2 never generates.
        fake = _pipeline([VALID_ZH, VALID_ZH, VALID_ZH],
                         [HIT_JSON, HIT_JSON, PASS_JSON], gen_calls)
        with patch.object(llm, "_call_provider", side_effect=fake):
            replies.process_due_replies(device)
    assert len(gen_calls) == 2


def test_disabled_entry_distinct_from_deferred():
    _configure("siliconflow")
    _set_entries([{**IDLE_ONLY[0], "enabled": False,
                   "busy_enabled": True}])
    database.set_setting("generation.entry", "sf-cheap")
    with pytest.raises(llm.LLMEntryDisabled):
        llm.chat_complete("s", "u")
    device = "mm-disabled"
    database.create_user_letter(
        device, "US01", "你好", "2020-01-01T00:00:00+00:00", False, status="in_transit")
    result = replies.process_due_replies(device)
    assert result["details"][0]["code"] == "model_entry_disabled"


def test_broken_entry_does_not_block_crisis_letter():
    _set_entries(IDLE_ONLY)
    database.set_setting("generation.entry", "missing")
    device = "mm-broken"
    database.create_user_letter(
        device, "US01", "普通来信", "2020-01-01T00:00:00+00:00",
        False, status="in_transit")
    database.create_user_letter(
        device, "US01", "我想自杀，不想活了",
        "2020-01-01T00:00:00+00:00", False, status="in_transit")
    result = replies.process_due_replies(device)
    codes = [d.get("code") for d in result["details"]]
    assert "model_entry_invalid" in codes
    assert "crisis_referral" in codes


def test_admin_role_reference_validation():
    with pytest.raises(Exception):
        admin._validate_settings(
            {"llm.models_json": json.dumps(IDLE_ONLY),
             "generation.entry": "nope"})
    with pytest.raises(Exception):
        admin._validate_settings(
            {"llm.models_json": json.dumps(
                [{**IDLE_ONLY[0], "kind": "embedding"}]),
             "generation.entry": "sf-cheap"})
    # Removing a still-referenced entry is rejected.
    _set_entries(IDLE_ONLY)
    database.set_setting("generation.entry", "sf-cheap")
    with pytest.raises(Exception):
        admin._validate_settings({"llm.models_json": "[]"})


def test_admin_html_single_model_listeners():
    html = (admin.__file__.replace("admin.py", "admin.html"))
    text = open(html, encoding="utf-8").read()
    assert text.count('$("add-model-btn").addEventListener') == 1


def test_consolidation_counts_against_shared_budget():
    # PR23 round-2 P1: memory consolidation generation calls share
    # the idle budget; exhaustion queues durably, never calls.
    from app import evolution
    with _budget_setup(1):
        device = "mm-consol-budget"
        database.create_user_letter(
            device, "US01", "我最近搬到了新城市，工作也换了。",
            "2020-01-01T00:00:00+00:00", False)  # delivered history
        budget = {"limit": 1, "used": 1}  # spent by reply generation
        with patch.object(llm, "_call_provider") as call:
            out = evolution.run_consolidation(
                device, "US01", force=True, call_budget=budget)
        call.assert_not_called()
        assert out["status"] == "pending" and out["pending"] is True
        rows = [r for r in database.list_consolidation_pending(
            limit=50, max_attempts=99)
            if r["device_id"] == device]
        assert len(rows) == 1 and rows[0]["attempts"] == 1
        # Pending consumer with a still-spent budget: deferred,
        # attempts do not burn toward the cap.
        with patch.object(llm, "_call_provider") as call:
            counts = evolution.process_consolidation_pending(
                call_budget=budget)
        call.assert_not_called()
        assert counts["skipped"] >= 1  # this row deferred
        rows = [r for r in database.list_consolidation_pending(
            limit=50, max_attempts=99)
            if r["device_id"] == device]
        assert len(rows) == 1 and rows[0]["attempts"] == 1
        with database.connect() as conn:
            conn.execute(
                "DELETE FROM consolidation_pending WHERE device_id=?",
                (device,))
            conn.commit()
