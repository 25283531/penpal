"""Wallet Batch 1B: aggregates + reserve/settle mechanism.
No live caps wired (Batch 2); mechanism only."""
import os, tempfile, threading
from datetime import datetime, timedelta, timezone
import pytest
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-w1b-"))
os.environ.setdefault("JWT_SECRET", "test-secret")
from app import database, usage_ledger as ul  # noqa: E402
database.init_db()

@pytest.fixture(autouse=True)
def _clean():
    with database.connect() as conn:
        for t in ("token_usage_ledger","token_usage_daily",
                  "letter_usage_budget","token_usage_reservation",
                  "token_usage_site_daily"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("DELETE FROM users WHERE email LIKE 'w1b%'")
        conn.execute("DELETE FROM devices WHERE device_id LIKE 'w1b%'")
    ul.clear_attribution(); yield; ul.clear_attribution()

def _q(sql, p=()):
    with database.connect() as conn:
        return [dict(r) for r in conn.execute(sql, p)]

def _record(rid="r1", device="w1b-dev", letter=1, chain="generation",
            usage=None, **kw):
    ul.set_attribution(chain=chain, device_id=device, letter_id=letter)
    return ul.record(rid, provider="siliconflow",
                     model="BAAI/bge-m3", chain_default=chain,
                     input_text="hello world", max_tokens=100,
                     usage=usage or {"prompt_tokens":10,
                                     "completion_tokens":5,
                                     "total_tokens":15}, **kw)

def test_record_aggregates_daily_letter_site():
    assert _record()
    assert not _record()  # duplicate request_id: no double agg
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["principal_key"]=="dev:w1b-dev" and d["total_tokens"]==15
    assert d["letters"]==1
    _record("r2")  # same letter retry: letters not recount
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==30 and d["letters"]==1
    lb=_q("SELECT * FROM letter_usage_budget")[0]
    assert lb["total_tokens"]==30
    site=_q("SELECT * FROM token_usage_site_daily")[0]
    assert site["total_tokens"]==30 and site["requests"]==2

def test_crisis_counts_site_not_cap():
    _record(chain="crisis_exempt")
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==0 and d["crisis_exempt_tokens"]==15
    assert _q("SELECT total_tokens FROM token_usage_site_daily")[0]["total_tokens"]==15

def test_reserve_cap_atomic_concurrent():
    results=[]
    def go():
        results.append(ul.reserve(
            principal_key="dev:w1b-dev", device_id="w1b-dev",
            letter_id=1, chain="consolidation", reserve_input=60,
            reserve_output=40, tier_cap=1000, daily_cap=250))
    threads=[threading.Thread(target=go) for _ in range(5)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert sum(1 for r in results if r)==2  # 2x100<=250, rest refused
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["reserved_tokens"]==200 and d["total_tokens"]==0

def test_reserve_settle_over_reserve_full_actual():
    rid=ul.reserve(principal_key="dev:w1b-dev", letter_id=1,
                   chain="consolidation", reserve_input=10,
                   reserve_output=10, daily_cap=1000)
    assert ul.settle(rid, 55, actual_input=30, actual_output=25)
    assert not ul.settle(rid, 55)  # idempotent
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==55 and d["reserved_tokens"]==0
    assert d["optional_tokens"]==55

def test_release_requires_not_sent():
    rid=ul.reserve(principal_key="dev:w1b-dev", chain="embedding",
                   reserve_input=10, daily_cap=1000)
    assert not ul.release(rid)
    assert ul.release(rid, not_sent=True)
    assert _q("SELECT reserved_tokens FROM token_usage_daily")[0]["reserved_tokens"]==0

def test_unresolved_cannot_reserve():
    assert ul.reserve(principal_key="unresolved:x", chain="embedding",
                      reserve_input=1, daily_cap=1000) is None
    assert ul.reserve(principal_key="system:unattributed",
                      chain="embedding", reserve_input=1) is None

def test_ttl_floor_above_http_timeout():
    rid=ul.reserve(principal_key="dev:w1b-dev", chain="embedding",
                   reserve_input=1, ttl_seconds=10)
    row=_q("SELECT * FROM token_usage_reservation")[0]
    exp=datetime.fromisoformat(row["expires_at"])
    created=datetime.fromisoformat(row["created_at"])
    assert (exp-created).total_seconds()>=ul.MIN_RESERVATION_TTL_SECONDS
    assert ul.MIN_RESERVATION_TTL_SECONDS>ul.MAX_HTTP_TIMEOUT_SECONDS

def test_reclaim_orphan_then_late_settle_delta():
    rid=ul.reserve(principal_key="dev:w1b-dev", letter_id=1,
                   chain="consolidation", provider="siliconflow",
                   model="BAAI/bge-m3", reserve_input=60,
                   reserve_output=40, daily_cap=1000)
    future=datetime.now(timezone.utc)+timedelta(hours=2)
    assert ul.reclaim_expired(now=future)==1
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==100 and d["reserved_tokens"]==0
    assert d["estimated_tokens"]==100
    # late settle: actual 130, adjust +30 only, no double deduct
    assert ul.settle(rid, 130, actual_input=80, actual_output=50)
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==130 and d["reserved_tokens"]==0

def test_record_with_reservation_settles_once():
    rid=ul.reserve(principal_key="dev:w1b-dev", letter_id=1,
                   chain="generation", reserve_input=10,
                   reserve_output=10, daily_cap=1000)
    assert _record(reservation_id=rid)
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==15 and d["reserved_tokens"]==0
    assert _q("SELECT status FROM token_usage_reservation")[0]["status"]=="settled"

def test_estimated_cost_split():
    _record(usage={"total_tokens":1000})  # estimated split
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["estimated_tokens"]==1000
    site=_q("SELECT * FROM token_usage_site_daily")[0]
    assert site["estimated_count"]==1

def test_merge_moves_aggregates_and_reservation():
    with database.connect() as conn:
        conn.execute("INSERT INTO devices (device_id, created_at)"
                     " VALUES ('w1b-src','2026-01-01')")
        conn.execute("INSERT INTO devices (device_id, created_at)"
                     " VALUES ('w1b-tgt','2026-01-01')")
        conn.execute("INSERT INTO users (email, password_hash, device_id,"
                     " created_at) VALUES ('w1b@x.com','x','w1b-tgt',"
                     " '2026-01-01')")
    _record(device="w1b-src")
    rid=ul.reserve(principal_key="dev:w1b-src", device_id="w1b-src",
                   letter_id=1, chain="consolidation",
                   reserve_input=50, daily_cap=1000)
    database.merge_device_data("w1b-src","w1b-tgt",retire_source=True)
    rows=_q("SELECT * FROM token_usage_daily")
    assert len(rows)==1 and rows[0]["principal_key"]=="acct:w1b-tgt"
    assert rows[0]["total_tokens"]==15 and rows[0]["reserved_tokens"]==50
    r=_q("SELECT * FROM token_usage_reservation")[0]
    assert r["principal_key"]=="acct:w1b-tgt" and r["status"]=="reserved"
    # settle after merge lands on target, idempotent merge
    assert ul.settle(rid, 40)
    database.merge_device_data("w1b-src","w1b-tgt")
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==55

def test_delete_principal_keeps_site():
    _record()
    with database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        counts=ul.delete_principal_in_txn(conn,"w1b-dev")
        conn.execute("COMMIT")
    assert counts["token_usage_ledger"]==1
    assert _q("SELECT * FROM token_usage_daily")==[]
    assert _q("SELECT total_tokens FROM token_usage_site_daily")[0]["total_tokens"]==15

def test_concurrent_migration_idempotent():
    # ChatGPT P2: real concurrent ALTER race on _migrate_columns
    with database.connect() as conn:
        cols=[r[1] for r in conn.execute(
            "PRAGMA table_info(token_usage_ledger)")]
        if "provider_total_tokens" in cols:
            conn.execute("ALTER TABLE token_usage_ledger"
                         " DROP COLUMN provider_total_tokens")
    errors=[]
    def go():
        try: database._migrate_columns()
        except Exception as e: errors.append(e)
    ts=[threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert errors==[]
    with database.connect() as conn:
        cols=[r[1] for r in conn.execute(
            "PRAGMA table_info(token_usage_ledger)")]
    assert cols.count("provider_total_tokens")==1

def _expire(rid):
    future=datetime.now(timezone.utc)+timedelta(hours=2)
    assert ul.reclaim_expired(now=future)==1

def test_late_record_uses_reservation_attribution_cross_day():
    rid=ul.reserve(principal_key="dev:w1b-dev", device_id="w1b-dev",
                   letter_id=1, chain="consolidation",
                   provider="siliconflow", model="BAAI/bge-m3",
                   reserve_input=60, reserve_output=40,
                   daily_cap=1000, day="2026-01-01")
    _expire(rid)
    # late record next day, actual 15 < reserved 100
    assert _record(reservation_id=rid)
    rows=_q("SELECT * FROM token_usage_daily ORDER BY day")
    old=[r for r in rows if r["day"]=="2026-01-01"][0]
    assert old["total_tokens"]==15 and old["reserved_tokens"]==0
    assert old["estimated_tokens"]==0  # actual exact: full clawback
    assert old["optional_tokens"]==15
    new=[r for r in rows if r["day"]!="2026-01-01"]
    assert all(r["total_tokens"]==0 for r in new)  # only letters row
    assert sum(r["letters"] for r in rows)==1
    site=_q("SELECT * FROM token_usage_site_daily")
    assert len(site)==1 and site[0]["day"]=="2026-01-01"
    assert site[0]["total_tokens"]==15 and site[0]["requests"]==1

def test_late_settle_estimated_clawback_and_estimated_actual():
    rid=ul.reserve(principal_key="dev:w1b-dev", letter_id=1,
                   chain="consolidation", reserve_input=60,
                   reserve_output=40, daily_cap=1000)
    _expire(rid)
    assert ul.settle(rid, 130, actual_input=80, actual_output=50,
                     estimated=1)
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==130 and d["estimated_tokens"]==130

def test_merge_then_late_record_no_stranded_reserved():
    with database.connect() as conn:
        conn.execute("INSERT INTO devices (device_id, created_at)"
                     " VALUES ('w1b-src','2026-01-01')")
        conn.execute("INSERT INTO devices (device_id, created_at)"
                     " VALUES ('w1b-tgt','2026-01-01')")
        conn.execute("INSERT INTO users (email, password_hash, device_id,"
                     " created_at) VALUES ('w1b@x.com','x','w1b-tgt',"
                     " '2026-01-01')")
    rid=ul.reserve(principal_key="dev:w1b-src", device_id="w1b-src",
                   letter_id=1, chain="consolidation",
                   provider="siliconflow", model="BAAI/bge-m3",
                   reserve_input=60, reserve_output=40, daily_cap=1000)
    _expire(rid)
    database.merge_device_data("w1b-src","w1b-tgt",retire_source=True)
    # late record still carries old device attribution
    assert _record(device="w1b-src", reservation_id=rid)
    rows=_q("SELECT * FROM token_usage_daily")
    assert all(r["principal_key"]!="dev:w1b-src"
               or r["total_tokens"]==0 for r in rows)
    tgt=[r for r in rows if r["principal_key"]=="acct:w1b-tgt"][0]
    assert tgt["total_tokens"]==15 and tgt["reserved_tokens"]==0
    assert tgt["estimated_tokens"]==0

def test_merge_same_device_no_self_delete():
    with database.connect() as conn:
        conn.execute("INSERT INTO devices (device_id, created_at)"
                     " VALUES ('w1b-dev','2026-01-01')")
        conn.execute("INSERT INTO users (email, password_hash, device_id,"
                     " created_at) VALUES ('w1b@x.com','x','w1b-dev',"
                     " '2026-01-01')")
    _record()  # acct:w1b-dev total 15
    with database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ul.merge_principal_in_txn(conn, "w1b-dev", "w1b-dev")
        conn.execute("COMMIT")
    rows=_q("SELECT * FROM token_usage_daily")
    assert len(rows)==1 and rows[0]["total_tokens"]==15

def test_record_after_settled_no_double_agg():
    rid=ul.reserve(principal_key="dev:w1b-dev", letter_id=1,
                   chain="generation", reserve_input=10,
                   reserve_output=10, daily_cap=1000)
    assert ul.settle(rid, 15, actual_input=10, actual_output=5)
    assert _record(reservation_id=rid)
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==15 and d["letters"]==1
    assert _q("SELECT total_tokens FROM token_usage_site_daily")==[]

def test_record_after_released_charges_once():
    rid=ul.reserve(principal_key="dev:w1b-dev", letter_id=1,
                   chain="generation", reserve_input=10,
                   reserve_output=10, daily_cap=1000)
    assert ul.release(rid, not_sent=True)
    assert _record(reservation_id=rid)
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==15 and d["reserved_tokens"]==0

def test_crisis_exempt_cannot_reserve():
    with pytest.raises(ValueError):
        ul.reserve(principal_key="dev:w1b-dev", chain="crisis_exempt",
                   reserve_input=10, daily_cap=1000)
    assert _q("SELECT * FROM token_usage_reservation")==[]
    assert _q("SELECT * FROM token_usage_daily")==[]

def _mk_src_tgt():
    with database.connect() as conn:
        conn.execute("INSERT INTO devices (device_id, created_at)"
                     " VALUES ('w1b-src','2026-01-01')")
        conn.execute("INSERT INTO devices (device_id, created_at)"
                     " VALUES ('w1b-tgt','2026-01-01')")
        conn.execute("INSERT INTO users (email, password_hash, device_id,"
                     " created_at) VALUES ('w1b@x.com','x','w1b-tgt',"
                     " '2026-01-01')")

def test_merge_during_http_reserved_then_record():
    # ChatGPT P1-01: reserve -> merge (still reserved, no reclaim)
    # -> late record with old device attribution.
    _mk_src_tgt()
    rid=ul.reserve(principal_key="dev:w1b-src", device_id="w1b-src",
                   letter_id=1, chain="consolidation",
                   provider="siliconflow", model="BAAI/bge-m3",
                   reserve_input=60, reserve_output=40, daily_cap=1000)
    database.merge_device_data("w1b-src","w1b-tgt",retire_source=True)
    assert _record(device="w1b-src", reservation_id=rid)
    rows=_q("SELECT * FROM token_usage_daily")
    assert len(rows)==1 and rows[0]["principal_key"]=="acct:w1b-tgt"
    assert rows[0]["total_tokens"]==15 and rows[0]["reserved_tokens"]==0
    assert rows[0]["letters"]==1
    led=_q("SELECT * FROM token_usage_ledger")[0]
    assert led["principal_key"]=="acct:w1b-tgt"
    assert led["device_id"]=="w1b-tgt"
    lb=_q("SELECT * FROM letter_usage_budget")[0]
    assert lb["principal_key"]=="acct:w1b-tgt" and lb["total_tokens"]==15

def test_site_estimated_count_rollback_late_exact():
    rid=ul.reserve(principal_key="dev:w1b-dev", letter_id=1,
                   chain="consolidation", provider="siliconflow",
                   model="BAAI/bge-m3", reserve_input=60,
                   reserve_output=40, daily_cap=1000)
    _expire(rid)
    site=_q("SELECT * FROM token_usage_site_daily")[0]
    assert site["estimated_count"]==1
    assert _record(reservation_id=rid)  # exact usage
    site=_q("SELECT * FROM token_usage_site_daily")[0]
    assert site["estimated_count"]==0 and site["requests"]==1
    assert site["total_tokens"]==15

def test_site_estimated_count_kept_late_estimated():
    rid=ul.reserve(principal_key="dev:w1b-dev", letter_id=1,
                   chain="consolidation", provider="siliconflow",
                   model="BAAI/bge-m3", reserve_input=60,
                   reserve_output=40, daily_cap=1000)
    _expire(rid)
    assert ul.settle(rid, 130, actual_input=80, actual_output=50,
                     estimated=1)
    site=_q("SELECT * FROM token_usage_site_daily")[0]
    assert site["estimated_count"]==1 and site["total_tokens"]==130

def test_settle_none_split_no_negative():
    rid=ul.reserve(principal_key="dev:w1b-dev", letter_id=1,
                   chain="consolidation", provider="siliconflow",
                   model="BAAI/bge-m3", reserve_input=60,
                   reserve_output=40, daily_cap=1000)
    _expire(rid)
    assert ul.settle(rid, 130)  # split unknown
    site=_q("SELECT * FROM token_usage_site_daily")[0]
    assert site["input_tokens"]==60 and site["output_tokens"]==40
    assert site["total_tokens"]==130 and site["estimated_count"]==0
    d=_q("SELECT * FROM token_usage_daily")[0]
    assert d["total_tokens"]==130 and d["estimated_tokens"]==0
