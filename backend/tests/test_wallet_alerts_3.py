"""Wallet Batch 3 + 1C: site alert lines (alert ONLY, never a
fuse), provider balance runway, admin three-zone read-only
report, kill-switch residual reservation reclaim, and the
failover integration path (ChatGPT batch-2 P2: real first-
provider failure recorded -> second provider reserve refused ->
letter queued wallet_paused -> next letter on same device
still processed, no generate_reply_text mock)."""
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-w3-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import admin, database, llm, usage_ledger as ul  # noqa: E402

database.init_db()
DEV = "w3-dev-secret-device"
NOW = datetime.now(timezone.utc)
TODAY = NOW.strftime("%Y-%m-%d")


@pytest.fixture(autouse=True)
def _clean():
    with database.connect() as conn:
        for t in ("token_usage_ledger", "token_usage_daily",
                  "letter_usage_budget", "token_usage_reservation",
                  "token_usage_site_daily", "violation_stats"):
            conn.execute(f"DELETE FROM {t}")
    for k, v in ul.WALLET_DEFAULTS.items():
        database.set_setting(k, v)
    database.set_setting("wallet.provider_balances_json", "")
    for k in ("dashscope.api_key", "siliconflow.api_key",
              "deepinfra.api_key"):
        database.set_setting(k, "")
    database.set_setting("review.enabled", "1")
    ul.clear_attribution()
    yield
    ul.clear_attribution()


def _site(day, provider="deepinfra", model="m", chain="generation",
          total=0, requests=1, estimated=0, cost_v=0.0, cost_e=0.0,
          currency="USD"):
    with database.connect() as conn:
        conn.execute(
            "INSERT INTO token_usage_site_daily (day, provider,"
            " model, chain, input_tokens, output_tokens,"
            " total_tokens, requests, estimated_count,"
            " estimated_cost, cost_verified, cost_estimated,"
            " currency) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(day,provider,model,chain) DO UPDATE SET"
            " total_tokens=total_tokens+excluded.total_tokens,"
            " requests=requests+excluded.requests,"
            " estimated_count=estimated_count+"
            "excluded.estimated_count,"
            " cost_verified=cost_verified+excluded.cost_verified,"
            " cost_estimated=cost_estimated+"
            "excluded.cost_estimated",
            (day, provider, model, chain, total, 0, total, requests,
             estimated, cost_v + cost_e, cost_v, cost_e, currency))


def _record(letter, total, device=DEV, chain="generation",
            provider="qwen"):
    ul.set_attribution(chain=chain, device_id=device,
                       letter_id=letter)
    assert ul.record(f"w3-{letter}-{total}-{chain}",
                     provider=provider, model="m",
                     chain_default=chain, input_text="x",
                     max_tokens=0,
                     usage={"prompt_tokens": total,
                            "completion_tokens": 0,
                            "total_tokens": total})


# --- site alert lines: alert only, never a fuse ------------------

def test_site_lines_warn_emergency_and_no_fuse():
    _site(TODAY, total=1_999_999)
    rep = ul.wallet_report()
    assert rep["site"]["level"] == "ok" and rep["alerts"] == []
    _site(TODAY, total=1)  # exactly 2M
    rep = ul.wallet_report()
    assert rep["site"]["level"] == "warn"
    assert rep["overall_level"] == "warn"
    assert rep["site"]["alert_only"] is True
    _site(TODAY, total=3_000_000)  # 5M emergency
    rep = ul.wallet_report()
    assert rep["site"]["level"] == "emergency"
    assert rep["overall_level"] == "emergency"
    # No fuse: optional gate still reserves for a user under
    # their own lines, required path untouched.
    ul.set_attribution(chain="consolidation", device_id=DEV,
                       letter_id=1)
    rid = ul.gate_optional(kind="consolidation",
                           chain="consolidation",
                           input_text="x", max_tokens=10)
    assert rid is not None


def test_site_crisis_counted_separately_in_total():
    _site(TODAY, total=100, chain="generation")
    _site(TODAY, total=50, chain="crisis_exempt")
    rep = ul.wallet_report()
    assert rep["site"]["today"]["total_tokens"] == 150
    assert rep["site"]["today"]["crisis_exempt_tokens"] == 50
    assert rep["site"]["by_chain_today"]["crisis_exempt"][
        "total_tokens"] == 50


def test_site_lines_hot_tunable_and_validated():
    database.set_setting("wallet.site_warn_tokens", "1000")
    database.set_setting("wallet.site_emergency_tokens", "2000")
    _site(TODAY, total=1500)
    assert ul.wallet_report()["site"]["level"] == "warn"
    with pytest.raises(admin.ApiError):
        admin._validate_settings(
            {"wallet.site_warn_tokens": "junk"})
    with pytest.raises(admin.ApiError):
        admin._validate_settings(
            {"wallet.site_warn_tokens": "9000000"})  # >= emergency
    ok = admin._validate_settings(
        {"wallet.site_warn_tokens": "3000000",
         "wallet.site_emergency_tokens": "9000000"})
    assert ok["wallet.site_warn_tokens"] == "3000000"


# --- provider balance runway -------------------------------------

def test_balance_runway_warn_emergency_ok():
    # 7 days x $1/day verified cost for deepinfra.
    for i in range(7):
        day = (NOW - timedelta(days=i)).strftime("%Y-%m-%d")
        _site(day, total=1000, cost_v=1.0)
    database.set_setting(
        "wallet.provider_balances_json",
        json.dumps({"deepinfra": {"balance": 5, "low": 1,
                                  "currency": "USD"}}))
    p = ul.wallet_report()["providers"][0]
    assert p["avg_daily_cost"] == 1.0 and p["days_observed"] == 7
    assert p["estimated_days_remaining"] == 5.0
    assert p["status"] == "warn"  # <7 days
    database.set_setting(
        "wallet.provider_balances_json",
        json.dumps({"deepinfra": {"balance": 2, "low": 1,
                                  "currency": "USD"}}))
    rep = ul.wallet_report()
    assert rep["providers"][0]["status"] == "emergency"  # <3
    assert rep["overall_level"] == "emergency"
    database.set_setting(
        "wallet.provider_balances_json",
        json.dumps({"deepinfra": {"balance": 30, "low": 1,
                                  "currency": "USD"}}))
    assert ul.wallet_report()["providers"][0]["status"] == "ok"


def test_balance_single_day_not_diluted_by_seven():
    _site(TODAY, total=1000, cost_v=7.0)  # one busy day only
    database.set_setting(
        "wallet.provider_balances_json",
        json.dumps({"deepinfra": {"balance": 14, "low": 0,
                                  "currency": "USD"}}))
    p = ul.wallet_report()["providers"][0]
    assert p["days_observed"] == 1 and p["avg_daily_cost"] == 7.0
    assert p["estimated_days_remaining"] == 2.0
    assert p["status"] == "emergency"


def test_balance_low_line_currency_and_unknown():
    _site(TODAY, total=10, cost_v=0.0)  # free / no cost
    database.set_setting(
        "wallet.provider_balances_json",
        json.dumps({"deepinfra": {"balance": 0.5, "low": 1,
                                  "currency": "USD"},
                    "siliconflow": {"balance": 100, "low": 10,
                                    "currency": "CNY"}}))
    rep = ul.wallet_report()
    by = {p["provider"]: p for p in rep["providers"]}
    assert by["deepinfra"]["status"] == "warn"  # below low line
    assert by["siliconflow"]["status"] == "no_recent_cost"
    # Currency mismatch: balance CNY vs cost USD -> no fake runway.
    _site(TODAY, provider="siliconflow", total=10, cost_v=1.0,
          currency="USD")
    rep = ul.wallet_report()
    by = {p["provider"]: p for p in rep["providers"]}
    assert by["siliconflow"]["status"] == "currency_mismatch"
    assert by["siliconflow"]["estimated_days_remaining"] is None
    assert any(a["code"] == "provider_balance_currency"
               for a in rep["alerts"])


def test_balance_validation_400s():
    for bad in ('{"deepinfra": {"balance": -1, "currency": "USD"}}',
                '{"deepinfra": {"balance": true, "currency": "USD"}}',
                '{"deepinfra": {"balance": 5, "low": true,'
                ' "currency": "USD"}}',
                '{"deepinfra": {"balance": 1, "currency": "US"}}',
                '{"Bad Provider!": {"balance": 1, "currency": "USD"}}',
                'not json', '[1,2]'):
        with pytest.raises(admin.ApiError):
            admin._validate_settings(
                {"wallet.provider_balances_json": bad})
    ok = admin._validate_settings(
        {"wallet.provider_balances_json":
         {"deepinfra": {"balance": 5, "currency": "usd"}}})
    stored = json.loads(ok["wallet.provider_balances_json"])
    assert stored["deepinfra"]["currency"] == "USD"
    # Read side: hand-written stored bool low/balance is dropped,
    # not float(True)==1.0.
    database.set_setting(
        "wallet.provider_balances_json",
        '{"deepinfra": {"balance": 5, "low": true,'
        ' "currency": "USD"}}')
    assert ul.provider_balances() == {}


def test_unpriced_rows_flag_cost_incomplete():
    _record(1, 100, provider="qwen")  # qwen/m unpriced -> NULL
    rep = ul.wallet_report()
    by = {p["provider"]: p for p in rep["providers"]}
    assert by["qwen"]["unpriced_requests_7d"] == 1
    assert by["qwen"]["cost_incomplete"] is True
    assert by["qwen"]["status"] == "cost_incomplete"
    assert by["qwen"]["estimated_days_remaining"] is None


def test_cost_incomplete_refuses_runway_not_ok():
    # ChatGPT W3-01: known cost $7 over 7 days + unpriced rows
    # must not yield a confident 14-day "ok" runway.
    for i in range(7):
        day = (NOW - timedelta(days=i)).strftime("%Y-%m-%d")
        _site(day, total=1000, cost_v=1.0)
    _record(1, 100, provider="deepinfra")  # model m unpriced
    database.set_setting(
        "wallet.provider_balances_json",
        json.dumps({"deepinfra": {"balance": 14, "low": 0,
                                  "currency": "USD"}}))
    rep = ul.wallet_report()
    p = {x["provider"]: x for x in rep["providers"]}["deepinfra"]
    assert p["cost_incomplete"] is True
    assert p["estimated_days_remaining"] is None
    assert p["status"] == "cost_incomplete"
    assert rep["overall_level"] == "warn"
    assert any(a["code"] == "provider_cost_incomplete"
               for a in rep["alerts"])


def test_zero_balance_emergency_outranks_mixed_and_incomplete():
    # ChatGPT W3-02: mixed currencies / incomplete cost refuse a
    # runway but must not mask a known zero balance.
    _site(TODAY, total=10, cost_v=1.0, currency="USD")
    _site(TODAY, model="m2", total=10, cost_v=1.0, currency="CNY")
    _record(1, 100, provider="deepinfra")  # also unpriced
    database.set_setting(
        "wallet.provider_balances_json",
        json.dumps({"deepinfra": {"balance": 0, "low": 0,
                                  "currency": "USD"}}))
    rep = ul.wallet_report()
    p = {x["provider"]: x for x in rep["providers"]}["deepinfra"]
    assert p["status"] == "emergency"
    assert p["estimated_days_remaining"] == 0.0
    assert p["cost_currency"] is None
    assert rep["overall_level"] == "emergency"
    assert any(a["level"] == "emergency"
               and a["code"] == "provider_balance"
               for a in rep["alerts"])


# --- health zone + hashed top ------------------------------------

def test_health_zone_and_top_hashed_no_raw_ids():
    _record(1, 5000)
    _record(2, 3000, device="w3-other-device")
    database.record_violation("wallet_optional_paused_cap")
    database.record_violation("usage_ledger_write_failed")
    rep = ul.wallet_report()
    blob = json.dumps(rep)
    assert DEV not in blob and "w3-other-device" not in blob
    assert "acct:" not in blob and "dev:" not in blob
    top = rep["health"]["top_principals_today"]
    assert top[0]["total_tokens"] == 5000
    assert len(top[0]["principal_hash"]) == 12
    assert rep["health"]["violations"][
        "wallet_optional_paused_cap"]["today"] == 1
    assert any(a["code"] == "usage_ledger_write_failed"
               for a in rep["alerts"])
    assert rep["health"]["estimated_share_today"] == 0.0


def test_admin_wallet_endpoint_requires_admin():
    class Req:
        cookies = {}
        headers = {}
    with pytest.raises(Exception):
        admin.admin_wallet(Req())


# --- kill switch residual reservations (xiaowei P2) --------------

def test_kill_switch_residual_reservation_reclaimed():
    ul.set_attribution(chain="consolidation", device_id=DEV,
                       letter_id=7)
    rid = ul.gate_optional(kind="consolidation",
                           chain="consolidation",
                           input_text="x" * 400, max_tokens=100)
    assert rid is not None
    # Operator flips the kill switch while the call is in flight:
    # no NEW reservations, but the residual one must not strand.
    database.set_setting("wallet.enabled", "0")
    assert ul.gate_optional(kind="consolidation",
                            chain="consolidation",
                            input_text="x", max_tokens=1) is None
    # Process dies before settle; reclaim runs regardless of the
    # switch (startup + scheduler pass) and conservatively
    # settles at the reserved amount.
    later = NOW + timedelta(hours=2)
    assert ul.reclaim_expired(now=later) == 1
    with database.connect() as conn:
        row = dict(conn.execute(
            "SELECT * FROM token_usage_reservation"
            " WHERE reservation_id=?", (rid,)).fetchone())
        daily = dict(conn.execute(
            "SELECT * FROM token_usage_daily WHERE day=?",
            (TODAY,)).fetchone())
    assert row["status"] == "estimated_timeout"
    assert daily["reserved_tokens"] == 0
    assert daily["total_tokens"] == row["reserved_total_tokens"]
    rep = ul.wallet_report()
    assert rep["health"]["expired_reservations_unreclaimed"] == 0
    assert rep["health"]["reservations_by_status"][
        "estimated_timeout"]["count"] == 1


def test_kill_switch_late_record_still_settles_residual():
    ul.set_attribution(chain="embedding", device_id=DEV,
                       letter_id=8)
    rid = ul.gate_optional(kind="embedding", chain="embedding",
                           input_text="x" * 40, max_tokens=0)
    database.set_setting("wallet.enabled", "0")
    # Late HTTP return after the switch: record() settles the
    # reservation normally (accounting never stops).
    assert ul.record("w3-late", provider="siliconflow",
                     model="BAAI/bge-m3", chain_default="embedding",
                     input_text="x" * 40, max_tokens=0,
                     usage={"prompt_tokens": 10,
                            "total_tokens": 10},
                     reservation_id=rid)
    with database.connect() as conn:
        row = dict(conn.execute(
            "SELECT * FROM token_usage_reservation"
            " WHERE reservation_id=?", (rid,)).fetchone())
        daily = dict(conn.execute(
            "SELECT * FROM token_usage_daily WHERE day=?",
            (TODAY,)).fetchone())
    assert row["status"] == "settled"
    assert daily["reserved_tokens"] == 0
    assert daily["total_tokens"] == 10


# --- failover integration (batch-2 P2) ---------------------------

class Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body or {}
        self.text = str(self._body)

    def json(self):
        return self._body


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


def test_failover_integration_queues_one_letter_continues():
    """Real chain, no generate_reply_text mock: letter 1 is at
    the 60k failover tier, first provider times out (recorded),
    second provider's reserve is refused before any HTTP, the
    letter queues wallet_paused; letter 2 on the same device
    fails over successfully and is replied."""
    from app import replies
    device = "w3-failover-dev"
    database.set_setting("dashscope.api_key", "test-key")
    database.set_setting("deepinfra.api_key", "test-key")
    database.set_setting("llm.qwen.enabled", "1")
    database.set_setting("llm.deepinfra.enabled", "1")
    database.set_setting("llm.default_provider", "qwen")
    database.set_setting("review.enabled", "1")
    database.set_setting("review.provider", "deepinfra")
    database.set_setting("review.model", "")
    l1 = database.create_user_letter(
        device, "US01", "第一封信，聊聊近况。",
        "2020-01-01T00:00:00+00:00", False, status="in_transit")
    l2 = database.create_user_letter(
        device, "US01", "第二封信，也聊聊。",
        "2020-01-01T00:00:00+00:00", False, status="in_transit")
    _record(l1["id"], 59950, device=device)
    urls = []

    def handler(url, payload):
        urls.append(url)
        if "dashscope" in url:
            raise httpx.ReadTimeout("slow")
        content = ('{"verdict": "pass", "findings": []}'
                   if "verdict" in str(payload)
                   else "收到你的信了，慢慢聊，我都记着呢。")
        return Resp(200, {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "total_tokens": 15}})

    with patch.object(llm.httpx, "Client", _client(handler)):
        result = replies.process_due_replies(device)
    codes = {d["letter_id"]: d.get("code")
             for d in result["details"]}
    assert codes[l1["id"]] == "wallet_paused"
    assert result["queued"] >= 1 and result["replied"] == 1
    # Letter 1: only the required first provider was sent (and
    # recorded as timeout); failover HTTP never left. Letter 2:
    # first timeout + failover success.
    with database.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM token_usage_ledger"
            " WHERE letter_id IN (?,?) ORDER BY id",
            (l1["id"], l2["id"]))]
    l1_rows = [r for r in rows if r["letter_id"] == l1["id"]
               and r["request_id"] != f"w3-{l1['id']}-59950-generation"]
    assert len(l1_rows) == 1
    assert l1_rows[0]["status"] == "timeout"
    l2_gen = [r for r in rows if r["letter_id"] == l2["id"]
              and r["chain"] == "generation"]
    assert [r["status"] for r in l2_gen] == ["timeout", "success"]
    # DeepInfra HTTP: letter-2 failover generation + its review
    # groups; letter 1's failover never left the gate (ledger
    # rows above are the per-letter proof).
    assert sum("deepinfra" in u for u in urls) >= 2
