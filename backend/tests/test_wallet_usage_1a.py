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
    usage_ledger.set_attribution(device_id="w1a-dev", letter_id=1)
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
    usage_ledger.set_attribution(device_id="w1a-dev", letter_id=1)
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
    usage_ledger.set_attribution(device_id="w1a-dev", letter_id=1)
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


# Gemini PR28 review fixes
def test_usage_context_explicit_none_clears_outer():
    usage_ledger.set_attribution(chain="generation",
                                 device_id="dev-x", letter_id=7)
    # Unpassed fields keep outer values...
    with usage_ledger.usage_context(chain="review"):
        assert usage_ledger._ctx.get()["device_id"] == "dev-x"
        assert usage_ledger._ctx.get()["letter_id"] == 7
    # ...explicit None clears them (mixed backfill must not
    # inherit a stale device/letter and charge the wrong user).
    with usage_ledger.usage_context(chain="embedding",
                                    device_id=None, letter_id=None):
        assert usage_ledger._ctx.get()["device_id"] is None
        assert usage_ledger._ctx.get()["letter_id"] is None
    # Outer context restored afterwards.
    assert usage_ledger._ctx.get()["device_id"] == "dev-x"


def test_normalize_usage_rejects_bool_and_nonfinite():
    # bool rejected -> input side unknown -> incomplete for chat
    assert usage_ledger.normalize_usage(
        {"prompt_tokens": True, "completion_tokens": 5}) is None
    assert usage_ledger.normalize_usage(
        {"prompt_tokens": float("inf"),
         "completion_tokens": float("nan")}) is None
    assert usage_ledger.normalize_usage(
        {"prompt_tokens": 10.9, "completion_tokens": 2}) == (10, 2)


def test_total_only_usage_chat_not_priced_as_input():
    # Chat: lone total must not be split as input-only.
    assert usage_ledger.normalize_usage(
        {"total_tokens": 100}) is None
    # Embedding: output is genuinely zero, input-only is right.
    assert usage_ledger.normalize_usage(
        {"total_tokens": 100}, total_as_input=True) == (100, 0)
    # End to end: chat total-only keeps the provider's accurate
    # total as the budget figure; only the split is heuristic
    # and marked estimated (cost therefore uncertain).
    usage_ledger.record(
        usage_ledger.new_request_id(), provider="deepinfra",
        model="deepseek-ai/DeepSeek-V3", chain_default="generation",
        input_text="你好世界", max_tokens=900,
        usage={"total_tokens": 100000}, output_text="你好")
    (row,) = _rows()
    assert row["estimated"] == 1
    assert row["input_tokens"] == 4 and row["output_tokens"] == 2
    assert row["provider_total_tokens"] == 100000
    assert row["total_tokens"] == 100000


def _record_usage(usage, chain_default="generation"):
    usage_ledger.record(
        usage_ledger.new_request_id(), provider="deepinfra",
        model="deepseek-ai/DeepSeek-V3", chain_default=chain_default,
        input_text="你好世界", max_tokens=900,
        usage=usage, output_text="你好")
    return _rows()[-1]


def test_provider_total_input_plus_total_derives_output():
    row = _record_usage({"prompt_tokens": 100, "total_tokens": 1000})
    assert row["input_tokens"] == 100
    assert row["output_tokens"] == 900  # exact arithmetic
    assert row["provider_total_tokens"] == 1000
    assert row["total_tokens"] == 1000 and row["estimated"] == 0


def test_provider_total_output_plus_total_derives_input():
    row = _record_usage({"completion_tokens": 50, "total_tokens": 1000})
    assert row["input_tokens"] == 950
    assert row["output_tokens"] == 50
    assert row["provider_total_tokens"] == 1000
    assert row["total_tokens"] == 1000 and row["estimated"] == 0


def test_provider_total_complete_consistent():
    row = _record_usage({"prompt_tokens": 100,
                         "completion_tokens": 50,
                         "total_tokens": 150})
    assert row["input_tokens"] == 100 and row["output_tokens"] == 50
    assert row["provider_total_tokens"] == 150
    assert row["total_tokens"] == 150 and row["estimated"] == 0


def test_provider_total_inconsistent_kept_raw_flagged():
    # Split sums to 150 but provider says 1000: raw total wins
    # for budget, split kept as reported, estimated flags the
    # inconsistency (and cost uncertainty).
    row = _record_usage({"prompt_tokens": 100,
                         "completion_tokens": 50,
                         "total_tokens": 1000})
    assert row["input_tokens"] == 100 and row["output_tokens"] == 50
    assert row["provider_total_tokens"] == 1000
    assert row["total_tokens"] == 1000 and row["estimated"] == 1


def test_provider_total_smaller_than_side_not_derived():
    # Raw provider total kept, but budget total never drops
    # below the known split sum (ChatGPT round-3 P1).
    row = _record_usage({"prompt_tokens": 100, "total_tokens": 80})
    assert row["input_tokens"] == 100
    assert row["output_tokens"] == 2  # heuristic, not negative
    assert row["provider_total_tokens"] == 80
    assert row["total_tokens"] == 102 and row["estimated"] == 1


def test_provider_total_smaller_than_output_budget_floor():
    row = _record_usage({"completion_tokens": 100,
                         "total_tokens": 80})
    assert row["output_tokens"] == 100
    assert row["provider_total_tokens"] == 80
    assert row["total_tokens"] == row["input_tokens"] + 100
    assert row["total_tokens"] >= 100 and row["estimated"] == 1


def test_provider_total_smaller_than_split_sum_budget_floor():
    row = _record_usage({"prompt_tokens": 100,
                         "completion_tokens": 50,
                         "total_tokens": 80})
    assert row["provider_total_tokens"] == 80
    assert row["total_tokens"] == 150 and row["estimated"] == 1


def test_embedding_total_only_is_input():
    row = _record_usage({"total_tokens": 77},
                        chain_default="embedding")
    assert row["input_tokens"] == 77 and row["output_tokens"] == 0
    assert row["provider_total_tokens"] == 77
    assert row["total_tokens"] == 77 and row["estimated"] == 0


def test_provider_total_column_migrates_existing_table():
    with database.connect() as conn:
        conn.execute(
            "ALTER TABLE token_usage_ledger"
            " DROP COLUMN provider_total_tokens")
    database._migrate_columns()
    row = _record_usage({"prompt_tokens": 1, "completion_tokens": 1,
                         "total_tokens": 2})
    assert row["provider_total_tokens"] == 2


def test_migrate_columns_idempotent_and_record_self_heals():
    # _migrate_columns with the column already present: no-op.
    database._migrate_columns()
    database._migrate_columns()
    # record() self-heal path: column dropped, no init_db run.
    with database.connect() as conn:
        conn.execute(
            "ALTER TABLE token_usage_ledger"
            " DROP COLUMN provider_total_tokens")
    row = _record_usage({"prompt_tokens": 3, "completion_tokens": 4,
                         "total_tokens": 7})
    assert row["provider_total_tokens"] == 7
    assert row["total_tokens"] == 7
    # Migration after self-heal (column now exists) stays a no-op,
    # the duplicate-column race outcome.
    database._migrate_columns()


def test_record_creates_table_when_missing():
    # Hot path no longer runs DDL; a not-yet-initialized DB still
    # self-heals via the no-such-table fallback.
    with database.connect() as conn:
        conn.execute("DROP TABLE token_usage_ledger")
    assert usage_ledger.record(
        usage_ledger.new_request_id(), provider="qwen",
        model="qwen-plus", chain_default="generation",
        input_text="x", max_tokens=1,
        usage={"prompt_tokens": 1, "completion_tokens": 1}) is True
    assert len(_rows()) == 1


# ChatGPT PR28 review fixes: exactly one row per HTTP attempt
@pytest.mark.parametrize("exc,status,total", [
    (httpx.ConnectError("x"), "not_sent", 0),
    (httpx.ConnectTimeout("x"), "not_sent", 0),
    (httpx.PoolTimeout("x"), "not_sent", 0),
    (httpx.ReadTimeout("x"), "timeout", None),
    (httpx.WriteTimeout("x"), "timeout", None),
    (httpx.ReadError("x"), "transport_error", None),
    (httpx.RemoteProtocolError("x"), "transport_error", None),
])
def test_chat_exception_classes_exactly_one_row(exc, status, total):
    _configure("qwen")
    def handler(url, payload):
        raise exc
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        with pytest.raises(llm._ProviderCallFailed):
            llm._call_provider(
                "qwen", [{"role": "user", "content": "你好"}],
                700, 0.7)
    (row,) = _rows()  # exactly one row
    assert row["status"] == status
    if total is not None:
        assert row["total_tokens"] == total and row["estimated"] == 0
    else:
        assert row["output_tokens"] == 700 and row["estimated"] == 1


@pytest.mark.parametrize("exc,status", [
    (httpx.PoolTimeout("x"), "not_sent"),
    (httpx.ReadTimeout("x"), "timeout"),
    (httpx.ReadError("x"), "transport_error"),
])
def test_embedding_exception_classes_exactly_one_row(exc, status):
    usage_ledger.set_attribution(device_id="w1a-dev", letter_id=1)
    _configure("siliconflow")
    def handler(url, payload):
        raise exc
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        with pytest.raises(llm._ProviderCallFailed):
            llm.call_embeddings("siliconflow", "BAAI/bge-m3", ["文本"])
    (row,) = _rows()
    assert row["status"] == status and row["chain"] == "embedding"


def test_chat_bad_body_typeerror_exactly_one_row():
    _configure("qwen")
    # body is a list: body["choices"] raises TypeError
    handler = lambda url, payload: Resp(200, ["not", "a", "dict"])
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        with pytest.raises(llm._ProviderCallFailed):
            llm._call_provider(
                "qwen", [{"role": "user", "content": "你好"}],
                700, 0.7)
    (row,) = _rows()
    assert row["status"] == "bad_body" and row["estimated"] == 1
    assert row["output_tokens"] == 700


def test_embedding_bad_body_attributeerror_exactly_one_row():
    usage_ledger.set_attribution(device_id="w1a-dev", letter_id=1)
    _configure("siliconflow")
    # data items are strings: d.get raises AttributeError
    handler = lambda url, payload: Resp(
        200, {"data": ["nope"], "usage": {"prompt_tokens": 3}})
    with patch.object(llm.httpx, "Client", _client_factory(handler)):
        with pytest.raises(llm._ProviderCallFailed):
            llm.call_embeddings("siliconflow", "BAAI/bge-m3", ["文本"])
    (row,) = _rows()
    assert row["status"] == "bad_body" and row["chain"] == "embedding"
    assert row["input_tokens"] == 3 and row["output_tokens"] == 0


def test_partial_usage_missing_side_estimated_not_zero():
    # Only prompt reported: output filled by heuristic, estimated=1
    # (cost therefore marked uncertain), known side kept exact.
    usage_ledger.record(
        usage_ledger.new_request_id(), provider="deepinfra",
        model="deepseek-ai/DeepSeek-V3", chain_default="generation",
        input_text="你好世界", max_tokens=900,
        usage={"prompt_tokens": 100}, output_text="你好呀")
    # Only completion reported: input filled by heuristic.
    usage_ledger.record(
        usage_ledger.new_request_id(), provider="deepinfra",
        model="deepseek-ai/DeepSeek-V3", chain_default="generation",
        input_text="你好世界", max_tokens=900,
        usage={"completion_tokens": 50}, output_text="你好呀")
    rows = _rows()
    assert rows[0]["input_tokens"] == 100
    assert rows[0]["output_tokens"] == 3
    assert rows[0]["estimated"] == 1
    assert rows[1]["input_tokens"] == 4
    assert rows[1]["output_tokens"] == 50
    assert rows[1]["estimated"] == 1


def test_principal_lookup_failure_not_downgraded_to_dev():
    def boom():
        raise RuntimeError("db down")
    with patch.object(usage_ledger.database, "connect", boom):
        assert usage_ledger._principal_key("dev-reg-1") == \
            "unresolved:dev-reg-1"


def test_replies_exception_restores_outer_attribution():
    from app import replies
    usage_ledger.set_attribution(chain="generation",
                                 device_id="outer-dev", letter_id=99)
    letter = {"id": 1, "character_id": "US01"}
    with patch.object(replies.database, "due_user_letters",
                      return_value=[letter]), \
            patch.object(replies.database, "claim_letter_processing",
                         return_value="lease-token"), \
            patch.object(replies.database, "release_letter_processing"), \
            patch.object(replies.database, "character_for_llm",
                         side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            replies.process_due_replies("dev-x")
    ctx = usage_ledger._ctx.get()
    assert ctx["device_id"] == "outer-dev" and ctx["letter_id"] == 99
