"""Wallet-defense Batch 1A: usage collection at the HTTP exit.

One ledger row per actual provider request, provider usage wins,
timeout/429/5xx charge the conservative estimate (refund whitelist
empty by default), connect-before-send charges zero, duplicate
request_id never double-counts, attribution carries
principal/device/letter/chain, and no text is ever stored.
Transport is scripted; no real keys.
"""
import os
import tempfile
from unittest.mock import patch

import httpx
import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-w1a-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import database, llm, usage_ledger  # noqa: E402

database.init_db()

KEYS = {"qwen": "dashscope.api_key",
        "siliconflow": "siliconflow.api_key",
        "deepinfra": "deepinfra.api_key"}


@pytest.fixture(autouse=True)
def _clean():
    with database.connect() as conn:
        conn.execute("DELETE FROM token_usage_ledger")
    usage_ledger.clear_attribution()
    yield
    for key in KEYS.values():
        database.set_setting(key, "")
    usage_ledger.clear_attribution()


def _configure(*provider_ids):
    for pid, key in KEYS.items():
        database.set_setting(key, "test-key" if pid in provider_ids
                             else "")
        database.set_setting(f"llm.{pid}.enabled", "1")


def _rows():
    with database.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM token_usage_ledger ORDER BY id")]


def _client_factory(handler):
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


def _chat_body(content="你好", usage=None):
    body = {"choices": [{"message": {"content": content}}]}
    if usage is not None:
        body["usage"] = usage
    return body


# ① generation success with provider usage
def test_success_uses_provider_usage():
    _configure("deepinfra")
    handler = lambda url, payload: Resp(200, _chat_body(
        usage={"prompt_tokens": 1234, "completion_tokens": 56,
               "total_tokens": 1290}))
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        out = llm._call_provider(
            "deepinfra", [{"role": "user", "content": "秘密信件内容"}],
            900, 0.7)
    assert out == "你好"
    (row,) = _rows()
    assert row["input_tokens"] == 1234
    assert row["output_tokens"] == 56
    assert row["total_tokens"] == 1290
    assert row["estimated"] == 0 and row["status"] == "success"
    assert row["chain"] == "generation"
    assert row["principal_key"] == "system:unattributed"
    # DeepSeek-V3 price known: cost computed, versioned.
    assert row["currency"] == "USD" and row["estimated_cost"] > 0
    assert row["pricing_version"] == usage_ledger.PRICING_VERSION
    # No text anywhere in the row.
    assert "秘密" not in str(row.values())


def test_success_without_usage_estimates():
    _configure("qwen")
    handler = lambda url, payload: Resp(200, _chat_body("回复文本啊"))
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        llm._call_provider(
            "qwen", [{"role": "user", "content": "你好世界 hello"}],
            900, 0.7)
    (row,) = _rows()
    assert row["estimated"] == 1
    assert row["input_tokens"] == usage_ledger.estimate_tokens(
        "你好世界 hello")
    assert row["output_tokens"] == 5
    # Unknown price: NULL cost, never fake zero.
    assert row["estimated_cost"] is None and row["currency"] is None


# ② timeout charges input estimate + full max_tokens
def test_timeout_charges_max_tokens():
    _configure("qwen")

    def handler(url, payload):
        raise httpx.ReadTimeout("slow")
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        with pytest.raises(llm._ProviderCallFailed):
            llm._call_provider(
                "qwen", [{"role": "user", "content": "你好"}],
                1600, 0.7)
    (row,) = _rows()
    assert row["status"] == "timeout" and row["estimated"] == 1
    assert row["output_tokens"] == 1600
    assert row["input_tokens"] == 2


def test_connect_error_charges_zero_not_sent():
    _configure("qwen")

    def handler(url, payload):
        raise httpx.ConnectError("refused")
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        with pytest.raises(llm._ProviderCallFailed):
            llm._call_provider(
                "qwen", [{"role": "user", "content": "你好"}],
                1600, 0.7)
    (row,) = _rows()
    assert row["status"] == "not_sent"
    assert row["total_tokens"] == 0


# ③ 429/500: refund whitelist empty -> conservative estimate
@pytest.mark.parametrize("status", [429, 500])
def test_http_error_conservative_no_refund(status):
    _configure("qwen")
    handler = lambda url, payload: Resp(status, {"error": "x"})
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        with pytest.raises(llm._ProviderCallFailed):
            llm._call_provider(
                "qwen", [{"role": "user", "content": "你好"}],
                700, 0.7)
    (row,) = _rows()
    assert row["status"] == "http_error" and row["estimated"] == 1
    assert row["output_tokens"] == 700
    assert usage_ledger.REFUND_WHITELIST == {}


# ④ first provider fails, second succeeds: both billed, two rows
def test_failover_each_attempt_own_row():
    _configure("qwen", "deepinfra")
    database.set_setting("llm.default_provider", "qwen")

    def handler(url, payload):
        if "dashscope" in url:
            raise httpx.ReadTimeout("slow")
        return Resp(200, _chat_body(usage={
            "prompt_tokens": 10, "completion_tokens": 5}))
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        out = llm.chat_complete("sys", "user", max_tokens=100)
    assert out == "你好"
    rows = _rows()
    assert len(rows) == 2
    assert rows[0]["provider"] == "qwen"
    assert rows[0]["status"] == "timeout"
    assert rows[0]["output_tokens"] == 100
    assert rows[1]["provider"] == "deepinfra"
    assert rows[1]["status"] == "success"
    assert rows[0]["request_id"] != rows[1]["request_id"]


def test_duplicate_request_id_never_double_counts():
    rid = usage_ledger.new_request_id()
    kw = dict(provider="qwen", model="qwen-plus",
              chain_default="generation", input_text="你好",
              max_tokens=10, usage={"prompt_tokens": 3,
                                    "completion_tokens": 2})
    assert usage_ledger.record(rid, **kw) is True
    assert usage_ledger.record(rid, **kw) is False
    assert len(_rows()) == 1


def test_attribution_principal_chain_letter():
    _configure("qwen")
    handler = lambda url, payload: Resp(200, _chat_body(
        usage={"prompt_tokens": 1, "completion_tokens": 1}))
    usage_ledger.set_attribution(chain="generation",
                                 device_id="dev-anon-1", letter_id=42)
    with usage_ledger.usage_context(chain="review"):
        with patch.object(llm.httpx, "Client",
                          _client_factory(handler)):
            llm._call_provider(
                "qwen", [{"role": "user", "content": "x"}], 400, 0.0)
    (row,) = _rows()
    assert row["chain"] == "review"
    assert row["device_id"] == "dev-anon-1"
    assert row["letter_id"] == 42
    assert row["principal_key"] == "dev:dev-anon-1"


def test_registered_device_principal_is_acct():
    with database.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (email, password_hash,"
            " device_id, created_at) VALUES (?,?,?,?)",
            ("a@example.com", "x", "dev-reg-1", "2026-12-24"))
    usage_ledger.record(
        usage_ledger.new_request_id(), provider="qwen",
        model="qwen-plus", chain_default="generation",
        input_text="x", max_tokens=1,
        usage={"prompt_tokens": 1, "completion_tokens": 1})
    # No device in context -> unattributed; now with device:
    usage_ledger.set_attribution(device_id="dev-reg-1")
    usage_ledger.record(
        usage_ledger.new_request_id(), provider="qwen",
        model="qwen-plus", chain_default="generation",
        input_text="x", max_tokens=1,
        usage={"prompt_tokens": 1, "completion_tokens": 1})
    rows = _rows()
    assert rows[0]["principal_key"] == "system:unattributed"
    assert rows[1]["principal_key"] == "acct:dev-reg-1"
    assert "a@example.com" not in str(rows)


def test_embedding_usage_and_free_price():
    _configure("siliconflow")
    handler = lambda url, payload: Resp(200, {
        "data": [{"index": 0, "embedding": [0.1, 0.2]}],
        "usage": {"prompt_tokens": 77, "total_tokens": 77}})
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        vecs = llm.call_embeddings("siliconflow", "BAAI/bge-m3",
                                   ["记忆文本"])
    assert vecs == [[0.1, 0.2]]
    (row,) = _rows()
    assert row["chain"] == "embedding"
    assert row["input_tokens"] == 77 and row["output_tokens"] == 0
    assert row["estimated"] == 0
    assert row["estimated_cost"] == 0.0 and row["currency"] == "CNY"


def test_embedding_timeout_estimates_input_only():
    _configure("deepinfra")

    def handler(url, payload):
        raise httpx.ReadTimeout("slow")
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        with pytest.raises(llm._ProviderCallFailed):
            llm.call_embeddings("deepinfra", "BAAI/bge-m3",
                                ["你好世界"])
    (row,) = _rows()
    assert row["status"] == "timeout"
    assert row["input_tokens"] == 4 and row["output_tokens"] == 0
    assert row["currency"] == "USD" and row["estimated_cost"] > 0


def test_bad_body_with_usage_still_accounts():
    _configure("qwen")
    handler = lambda url, payload: Resp(200, {
        "unexpected": True,
        "usage": {"prompt_tokens": 9, "completion_tokens": 9}})
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        with pytest.raises(llm._ProviderCallFailed):
            llm._call_provider(
                "qwen", [{"role": "user", "content": "x"}], 100, 0.7)
    (row,) = _rows()
    assert row["status"] == "bad_body"
    assert row["total_tokens"] == 18 and row["estimated"] == 0


def test_estimate_tokens_conservative():
    assert usage_ledger.estimate_tokens("") == 0
    assert usage_ledger.estimate_tokens("你好世界") == 4
    assert usage_ledger.estimate_tokens("hello world!") == 3
    assert usage_ledger.estimate_tokens("a") == 1
