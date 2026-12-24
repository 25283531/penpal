"""Wallet Batch 2: live cap gate for optional / failover calls.

Letter tier lines 40k consolidation / 50k embedding+exploration /
60k failover, per-user daily 250k (admin settings wallet.*,
hot-tunable). Required generation/review first provider and
crisis_exempt are never gated; counting failure and unresolved
identity pause optional only. Transport is scripted.
"""
import os
import tempfile
from unittest.mock import patch

import httpx
import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-w2-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import database, llm, usage_ledger as ul  # noqa: E402

database.init_db()
DEV = "w2-dev"


@pytest.fixture(autouse=True)
def _clean():
    with database.connect() as conn:
        for t in ("token_usage_ledger", "token_usage_daily",
                  "letter_usage_budget", "token_usage_reservation",
                  "token_usage_site_daily", "violation_stats"):
            conn.execute(f"DELETE FROM {t}")
    for k, v in ul.WALLET_DEFAULTS.items():
        database.set_setting(k, v)
    for k in ("dashscope.api_key", "siliconflow.api_key",
              "deepinfra.api_key"):
        database.set_setting(k, "")
    ul.clear_attribution()
    yield
    ul.clear_attribution()


def _configure(*pids):
    keys = {"qwen": "dashscope.api_key",
            "siliconflow": "siliconflow.api_key",
            "deepinfra": "deepinfra.api_key"}
    for pid, key in keys.items():
        database.set_setting(key, "test-key" if pid in pids else "")
        database.set_setting(f"llm.{pid}.enabled", "1")


def _seed_letter_total(letter, total, device=DEV):
    ul.set_attribution(chain="generation", device_id=device,
                       letter_id=letter)
    assert ul.record(f"seed-{letter}-{total}", provider="qwen",
                     model="m", chain_default="generation",
                     input_text="x", max_tokens=0,
                     usage={"prompt_tokens": total,
                            "completion_tokens": 0,
                            "total_tokens": total})


def _seed_daily_total(total, device=DEV):
    _seed_letter_total(999, total, device)


def _client(handler):
    class Client:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            return handler(url, json)
    return Client


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body or {}
        self.text = str(self._body)

    def json(self):
        return self._body


def _chat(content="你好"):
    return {"choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "total_tokens": 15}}


def _rows():
    with database.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM token_usage_ledger ORDER BY id")]


def _violations():
    with database.connect() as conn:
        return {r["type"]: r["count"] for r in conn.execute(
            "SELECT * FROM violation_stats")}


# --- tier lines -------------------------------------------------

def test_consolidation_paused_at_40k_letter_tier():
    _configure("qwen")
    _seed_letter_total(1, 39950)
    calls = []
    handler = lambda url, payload: calls.append(url) or Resp(200, _chat())
    ul.set_attribution(chain="consolidation", device_id=DEV,
                       letter_id=1)
    with patch.object(llm.httpx, "Client", _client(handler)):
        with pytest.raises(ul.OptionalCallPaused) as e:
            llm.chat_complete("sys", "user", max_tokens=800)
    assert e.value.reason == "cap"
    assert calls == []  # nothing sent
    assert _violations()["wallet_optional_paused_cap"] == 1


def test_consolidation_under_tier_reserves_and_settles():
    _configure("qwen")
    _seed_letter_total(1, 1000)
    handler = lambda url, payload: Resp(200, _chat())
    ul.set_attribution(chain="consolidation", device_id=DEV,
                       letter_id=1)
    with patch.object(llm.httpx, "Client", _client(handler)):
        assert llm.chat_complete("sys", "user", max_tokens=800) == "你好"
    with database.connect() as conn:
        lb = dict(conn.execute(
            "SELECT * FROM letter_usage_budget WHERE letter_id=1"
        ).fetchone())
        res = [dict(r) for r in conn.execute(
            "SELECT * FROM token_usage_reservation")]
    assert lb["total_tokens"] == 1015 and lb["reserved_tokens"] == 0
    assert len(res) == 1 and res[0]["status"] == "settled"
    assert res[0]["tier_cap"] == 40000


def test_embedding_paused_at_50k_and_daily_line():
    _configure("siliconflow")
    _seed_letter_total(2, 49999)
    ul.set_attribution(chain="embedding", device_id=DEV, letter_id=2)
    handler = lambda url, payload: Resp(200, {"data": []})
    with patch.object(llm.httpx, "Client", _client(handler)):
        with pytest.raises(ul.OptionalCallPaused):
            llm.call_embeddings("siliconflow", "BAAI/bge-m3",
                                ["记忆文本啊啊啊"])
    # Daily line: fresh letter, daily total at cap.
    with database.connect() as conn:
        for t in ("token_usage_ledger", "token_usage_daily",
                  "letter_usage_budget"):
            conn.execute(f"DELETE FROM {t}")
    _seed_daily_total(250000)
    ul.set_attribution(chain="embedding", device_id=DEV, letter_id=3)
    with patch.object(llm.httpx, "Client", _client(handler)):
        with pytest.raises(ul.OptionalCallPaused) as e:
            llm.call_embeddings("siliconflow", "BAAI/bge-m3", ["x"])
    assert e.value.reason == "cap"


def test_failover_second_provider_paused_at_60k():
    _configure("qwen", "deepinfra")
    database.set_setting("llm.default_provider", "qwen")
    _seed_letter_total(4, 59950)
    urls = []

    def handler(url, payload):
        urls.append(url)
        raise httpx.ReadTimeout("slow")
    ul.set_attribution(chain="generation", device_id=DEV, letter_id=4)
    with patch.object(llm.httpx, "Client", _client(handler)):
        with pytest.raises(ul.OptionalCallPaused):
            llm.chat_complete("sys", "user", max_tokens=100)
    assert len(urls) == 1  # required first sent, failover not sent


def test_failover_under_tier_still_works():
    _configure("qwen", "deepinfra")
    database.set_setting("llm.default_provider", "qwen")
    _seed_letter_total(4, 1000)

    def handler(url, payload):
        if "dashscope" in url:
            raise httpx.ReadTimeout("slow")
        return Resp(200, _chat())
    ul.set_attribution(chain="generation", device_id=DEV, letter_id=4)
    with patch.object(llm.httpx, "Client", _client(handler)):
        assert llm.chat_complete("sys", "user",
                                 max_tokens=100) == "你好"
    assert len(_rows()) == 3  # seed + timeout + failover success


# --- required / crisis never gated ------------------------------

def test_required_generation_over_all_caps_still_sent():
    _configure("qwen")
    _seed_letter_total(5, 300000)  # over letter + daily lines
    handler = lambda url, payload: Resp(200, _chat())
    ul.set_attribution(chain="generation", device_id=DEV, letter_id=5)
    with patch.object(llm.httpx, "Client", _client(handler)):
        assert llm.chat_complete("sys", "user",
                                 max_tokens=100) == "你好"
    ul.set_attribution(chain="review", device_id=DEV, letter_id=5)
    with patch.object(llm.httpx, "Client", _client(handler)):
        assert llm.chat_complete("sys", "user",
                                 max_tokens=100) == "你好"


def test_crisis_never_gated_even_failover():
    _configure("qwen", "deepinfra")
    database.set_setting("llm.default_provider", "qwen")
    _seed_letter_total(6, 300000)

    def handler(url, payload):
        if "dashscope" in url:
            raise httpx.ReadTimeout("slow")
        return Resp(200, _chat())
    ul.set_attribution(chain="crisis_exempt", device_id=DEV,
                       letter_id=6)
    with patch.object(llm.httpx, "Client", _client(handler)):
        assert llm.chat_complete("sys", "user",
                                 max_tokens=100) == "你好"
    assert ul.gate_optional(kind="failover", chain="crisis_exempt",
                            input_text="x", max_tokens=1) is None


# --- counting failure / unresolved / system ---------------------

def test_counting_failure_pauses_optional_not_required(monkeypatch):
    _configure("qwen")
    ul.set_attribution(chain="consolidation", device_id=DEV,
                       letter_id=7)
    monkeypatch.setattr(
        ul, "reserve",
        lambda **kw: (_ for _ in ()).throw(
            ul.UsageAccountingError("db down")))
    handler = lambda url, payload: Resp(200, _chat())
    with patch.object(llm.httpx, "Client", _client(handler)):
        with pytest.raises(ul.OptionalCallPaused) as e:
            llm.chat_complete("sys", "user", max_tokens=800)
    assert e.value.reason == "counting_failure"
    assert _violations()[
        "wallet_optional_paused_counting_failure"] == 1
    # Required path unaffected by the same failure.
    ul.set_attribution(chain="generation", device_id=DEV, letter_id=7)
    with patch.object(llm.httpx, "Client", _client(handler)):
        assert llm.chat_complete("sys", "user",
                                 max_tokens=100) == "你好"


def test_unresolved_and_system_optional_paused(monkeypatch):
    _configure("siliconflow")
    handler = lambda url, payload: Resp(200, {"data": []})
    # system: no device attribution
    ul.set_attribution(chain="embedding", device_id=None,
                       letter_id=None)
    with patch.object(llm.httpx, "Client", _client(handler)):
        with pytest.raises(ul.OptionalCallPaused) as e:
            llm.call_embeddings("siliconflow", "BAAI/bge-m3", ["x"])
    assert e.value.reason == "system"
    # unresolved: identity lookup failure
    monkeypatch.setattr(ul, "_principal_key",
                        lambda device_id: f"unresolved:{device_id}")
    ul.set_attribution(chain="embedding", device_id=DEV, letter_id=8)
    with patch.object(llm.httpx, "Client", _client(handler)):
        with pytest.raises(ul.OptionalCallPaused) as e:
            llm.call_embeddings("siliconflow", "BAAI/bge-m3", ["x"])
    assert e.value.reason == "unresolved"
    assert _rows() == []  # nothing sent, nothing recorded


# --- settings hot-tune + kill switch ----------------------------

def test_caps_hot_tunable_and_kill_switch():
    _configure("qwen")
    database.set_setting("wallet.tier_consolidation", "2000")
    _seed_letter_total(9, 1500)
    handler = lambda url, payload: Resp(200, _chat())
    ul.set_attribution(chain="consolidation", device_id=DEV,
                       letter_id=9)
    with patch.object(llm.httpx, "Client", _client(handler)):
        with pytest.raises(ul.OptionalCallPaused):
            llm.chat_complete("sys", "user", max_tokens=800)
    database.set_setting("wallet.enabled", "0")
    with patch.object(llm.httpx, "Client", _client(handler)):
        assert llm.chat_complete("sys", "user",
                                 max_tokens=800) == "你好"
    # Malformed cap falls back to default, never zero/disabled.
    database.set_setting("wallet.enabled", "1")
    database.set_setting("wallet.daily_cap", "junk")
    assert ul.wallet_caps()["daily_cap"] == 250000


# --- exploration -------------------------------------------------

def test_exploration_allowed_lines():
    assert ul.exploration_allowed(DEV, 10)
    _seed_letter_total(10, 50000)
    assert not ul.exploration_allowed(DEV, 10)
    assert ul.exploration_allowed(DEV, 11)  # other letter, daily ok
    _seed_daily_total(200000)
    assert not ul.exploration_allowed(DEV, 11)


# --- privacy three copies ---------------------------------------

def test_privacy_letter_length_and_usage_disclosure():
    import pathlib
    from app import email_auth, public_pages
    assert "2,000 non-space characters in Chinese or 6,000" \
        in public_pages.privacy_page_html()
    assert "Model usage records" in public_pages.privacy_page_html()
    raw = (pathlib.Path(__file__).resolve().parents[2]
           / "app/app/src/main/res/raw/privacy_policy.txt")
    for text in (raw.read_text(encoding="utf-8"),
                 email_auth.PRIVACY_TEXT):
        assert "中2000/英6000非空白字符" in text
        assert "用量记录" in text and "90天" in text
        assert "≤2000字" not in text
