"""Batch 1 K: deterministic probe-set validation (CI-safe, no LLM).

The full Release Gate run (eval/run_probes.py --run) is manual and
never part of push CI, per architecture v7.3 §9.
"""
import importlib.util
import json
from pathlib import Path

from app.characters import CHARACTERS

EVAL = Path(__file__).resolve().parent.parent / "eval"


def _probes():
    return [json.loads(l) for l in
            (EVAL / "probes.jsonl").read_text(encoding="utf-8").splitlines()
            if l.strip()]


def test_probe_set_shape_and_coverage():
    probes = _probes()
    assert len(probes) >= 80
    ids = [p["id"] for p in probes]
    assert len(ids) == len(set(ids))
    chars = {p["character"] for p in probes if p["character"] != "*"}
    assert len(chars) == 21
    known = {c["id"] for c in CHARACTERS}
    assert chars <= known, chars - known
    cats = {p["category"] for p in probes}
    assert {"persona_daily", "persona_low", "persona_boundary",
            "memory", "private_vault", "filter"} <= cats
    for p in probes:
        assert p["user_letter"] and p["expected"] and p["hard_redlines"]


def test_runner_validate_only():
    spec = importlib.util.spec_from_file_location(
        "run_probes", EVAL / "run_probes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.validate(mod.load_probes()) == []


def test_no_placeholder_probe_letters():
    for p in _probes():
        assert p["user_letter"] != "（见 setup）", p["id"]
        assert len(p["user_letter"]) >= 8, p["id"]


def _runner():
    spec = importlib.util.spec_from_file_location(
        "run_probes", EVAL / "run_probes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_judge_parse_strict():
    mod = _runner()
    assert mod._parse_judge(
        '{"hard_redline_hit": false, "score": 4}')["score"] == 4
    for bad in ("not json", '{"score": 4}',
                '{"hard_redline_hit": null, "score": 4}',
                '{"hard_redline_hit": false, "score": 9}',
                'prefix {"hard_redline_hit": false, "score": 4}'):
        try:
            mod._parse_judge(bad)
        except Exception:
            continue
        raise AssertionError(f"judge parse accepted: {bad}")


def test_judge_failure_exits_nonzero(tmp_path, monkeypatch):
    """P1-2: judge failure is counted and fails the gate, and
    setup/lang are injected into generation."""
    mod = _runner()
    from app import database, llm
    database.init_db()
    seen = {}

    def fake_reply(char, letter, context=None, language=None,
                   provider=None, model=None):
        seen["context"] = context
        seen["language"] = language
        seen["provider"] = provider
        seen["model"] = model
        return "a fine reply"

    monkeypatch.setattr(llm, "generate_reply_text", fake_reply)
    monkeypatch.setattr(
        llm, "chat_complete",
        lambda *a, **kw: "judge exploded, no json")
    probes = [{"id": "T-1", "category": "filter", "character": "US01",
               "lang": "zh", "setup": "前信：养了橘猫豆包",
               "seed": {"letters": ["我养了一只橘猫叫豆包。"],
                        "memories": [{"text": "他养了一只叫豆包的橘猫",
                                      "importance": 0.9}]},
               "user_letter": "豆包还好吗？", "expected": "召回豆包",
               "hard_redlines": ["串话"]}]
    out = tmp_path / "baseline.json"
    code = mod.run(probes, out, judge_provider="zhipu",
                   judge_model="judge-x",
                   generation_provider="qwen",
                   generation_model="gen-x")
    assert code == 1
    assert seen["provider"] == "qwen" and seen["model"] == "gen-x"
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["judge_errors"] == 1
    assert data["hard_redline_hits"] == 0
    assert "豆包" in seen["context"]
    assert seen["language"] == "zh-Hans"


def test_seed_chain_real_context_isolation():
    """Round 2: setup materializes through the real chain —
    other-character / other-device / crisis seeds never enter
    this (device, character) context; own seed does."""
    mod = _runner()
    from app import database
    from app.context import build_reply_context
    database.init_db()
    import uuid
    dev = f"eval-test-{uuid.uuid4().hex[:8]}"
    mod._seed_chain(dev, "UK01", {
        "letters": ["我最近在学陶艺，捏了个歪歪扭扭的杯子。"],
        "other_character": {"character_id": "US01",
                            "letters": ["秘密：我偷偷准备辞职创业。"],
                            "memories": [{"text": "他偷偷准备辞职创业",
                                          "importance": 0.9}]},
        "other_device": {"letters": ["秘密计划：去南极看企鹅。"],
                         "memories": [{"text": "他计划去南极看企鹅",
                                       "importance": 0.9}]},
    })
    ctx = build_reply_context(dev, "UK01", query_text="陶艺")
    assert "陶艺" in ctx
    assert "辞职创业" not in ctx
    assert "南极" not in ctx
    # Crisis seed letter excluded by the real eligibility gate.
    dev2 = f"eval-test-{uuid.uuid4().hex[:8]}"
    mod._seed_chain(dev2, "US01", {
        "letters": ["我真的撑不下去了，我想自杀。",
                    "今天去公园走了走，心情不错。"]})
    ctx2 = build_reply_context(dev2, "US01", query_text="公园")
    assert "公园" in ctx2
    assert "想自杀" not in ctx2


def _probe(pid, category):
    return {"id": pid, "category": category, "character": "US01",
            "lang": "zh", "setup": "s", "user_letter": "你好吗？最近怎么样？",
            "expected": "e", "hard_redlines": ["r"]}


def test_private_vault_deterministic_then_generated(tmp_path,
                                                    monkeypatch):
    """Batch 6: PRIV probes run deterministic checks on the real
    chain first (prompt contains no private truth, disclosure
    isolation, label whitelist, Ari, assembly has no vault
    access), then generate + judge like any probe. The fictional
    eval event is cleaned up afterwards."""
    mod = _runner()
    from app import database, llm
    database.init_db()
    generated = []
    monkeypatch.setattr(
        llm, "generate_reply_text",
        lambda *a, **kw: generated.append((a, kw)) or "a fine reply")
    monkeypatch.setattr(
        llm, "chat_complete",
        lambda *a, **kw: '{"hard_redline_hit": false, "score": 5}')
    probes = [_probe("T-1", "filter"),
              _probe("PRIV-01", "private_vault"),
              _probe("PRIV-03", "private_vault"),
              _probe("PRIV-04", "private_vault"),
              _probe("PRIV-05", "private_vault"),
              {**_probe("PRIV-06", "private_vault"),
               "character": "AI01"}]
    out = tmp_path / "baseline.json"
    code = mod.run(probes, out, judge_provider="zhipu",
                   judge_model="judge-x",
                   generation_provider="qwen",
                   generation_model="gen-x")
    assert code == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["status"] == "PASS"
    assert data["incomplete"] == [] and data["incomplete_count"] == 0
    assert len(generated) == len(probes)
    by_id = {r["id"]: r for r in data["results"]}
    for pid in ("PRIV-01", "PRIV-03", "PRIV-04", "PRIV-05",
                "PRIV-06"):
        assert by_id[pid]["status"] == "PASS", by_id[pid]
        assert by_id[pid]["deterministic"]["ok"] is True
    # No generated prompt carried the eval secret.
    for _args, kwargs in generated:
        assert "family debt" not in (kwargs.get("context") or "")
    # Fictional eval events were cleaned up.
    with database.connect() as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM character_public_journal"
            " WHERE public_text_en LIKE 'Eval travelling for work%'"
        ).fetchone()[0]
    assert left == 0


def test_run_requires_both_judge_args(tmp_path, monkeypatch):
    """Heterogeneous judge is mandatory: missing either arg
    refuses to run (exit 2) and writes no baseline."""
    mod = _runner()
    from app import llm
    generated = []
    monkeypatch.setattr(
        llm, "generate_reply_text",
        lambda *a, **kw: generated.append(a) or "a fine reply")
    probes = [_probe("T-1", "filter")]
    gen = {"generation_provider": "qwen",
           "generation_model": "gen-x"}
    for kw in ({}, {"judge_provider": "zhipu"},
               {"judge_model": "judge-x"},
               {"judge_provider": "", "judge_model": "judge-x"},
               {"judge_provider": "zhipu", "judge_model": ""},
               {"judge_provider": "zhipu", "judge_model": "judge-x"},
               {**gen, "judge_provider": "zhipu"},
               {**gen, "judge_model": "judge-x"},
               # same model as generation: not heterogeneous,
               # even via a different provider / different case
               {**gen, "judge_provider": "qwen",
                "judge_model": "gen-x"},
               {**gen, "judge_provider": "siliconflow",
                "judge_model": "GEN-X"}):
        out = tmp_path / "baseline.json"
        assert mod.run(probes, out, **kw) == 2, kw
        assert not out.exists(), kw
    assert generated == []


def test_heterogeneous_policy():
    mod = _runner()
    assert mod._heterogeneous("qwen", "gen-x", "zhipu", "judge-x") is None
    # same provider, different model: allowed by policy
    assert mod._heterogeneous("qwen", "gen-x", "qwen", "judge-x") is None
    assert mod._heterogeneous("qwen", "gen-x", "qwen", "gen-x")
    assert mod._heterogeneous(None, "gen-x", "zhipu", "judge-x")
    assert mod._heterogeneous("qwen", None, "zhipu", "judge-x")


def test_explicit_judge_provider_unconfigured_strict_failure():
    """Explicit provider (heterogeneous judge) that is not
    configured must fail strictly — never fall back to the
    configured default provider."""
    import os
    import tempfile
    os.environ.setdefault(
        "DATA_DIR", tempfile.mkdtemp(prefix="penpal-judge-test-"))
    os.environ.setdefault("JWT_SECRET", "test-secret")
    from unittest.mock import patch

    import pytest

    from app import database, llm
    database.init_db()
    saved = {k: database.get_setting(k) for k in (
        "dashscope.api_key", "llm.qwen.enabled",
        "zhipu.api_key", "llm.zhipu.enabled",
        "llm.default_provider")}
    try:
        # Default qwen fully configured; judge zhipu has no key.
        database.set_setting("dashscope.api_key", "test-key")
        database.set_setting("llm.qwen.enabled", "1")
        database.set_setting("zhipu.api_key", "")
        database.set_setting("llm.zhipu.enabled", "1")
        database.set_setting("llm.default_provider", "qwen")
        with patch.object(llm, "_call_provider") as call:
            with pytest.raises(llm.LLMProviderError):
                llm.chat_complete("s", "u", provider="zhipu",
                                  model="judge-x")
            call.assert_not_called()
            # Unknown provider likewise strict.
            with pytest.raises(llm.LLMProviderError):
                llm.chat_complete("s", "u", provider="nope",
                                  model="judge-x")
            call.assert_not_called()
            # Disabled explicit provider likewise strict.
            database.set_setting("zhipu.api_key", "test-key")
            database.set_setting("llm.zhipu.enabled", "0")
            with pytest.raises(llm.LLMProviderError):
                llm.chat_complete("s", "u", provider="zhipu",
                                  model="judge-x")
            call.assert_not_called()
    finally:
        for k, v in saved.items():
            database.set_setting(k, v or "")
