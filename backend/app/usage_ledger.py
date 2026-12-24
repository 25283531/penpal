"""Wallet-defense Batch 1A: per-request token usage ledger.

Every actual HTTP request to a model provider (generation, semantic
review, consolidation, embedding, crisis adjudication, and each
failover attempt) writes exactly one row to ``token_usage_ledger``
at the HTTP exit in app/llm.py — never at a higher layer, so
retries/failover cannot escape accounting. Rows carry numbers and
identifiers only: never letter text, prompts, or model output.

Accounting rules (wallet scheme §4, frozen):
- Provider ``usage`` wins when present (estimated=0). The
  provider-reported ``total_tokens`` is preserved verbatim in
  ``provider_total_tokens`` and ``total_tokens`` (the budget
  figure) prefers it over the input+output split sum: a chat
  response reporting only a total must not lose that accurate
  total to a character heuristic. When one split side plus the
  total are reported, the other side is derived arithmetically
  (exact, estimated stays 0). When the split cannot be derived
  (total-only, or total smaller than a reported side, or split
  sum disagreeing with the total), the split is heuristic /
  inconsistent and the row carries estimated=1 — which also
  marks estimated_cost as uncertain, since it is priced from
  that split, not from the provider total.
- No usage -> character heuristic (CJK 1 char = 1 token, other
  text 4 chars = 1 token, rounded up). This is an approximation,
  not an upper bound: real tokenizers can count either side of
  it. Rows using it carry estimated=1, and their estimated_cost
  is likewise a heuristic figure, not a billed amount.
- Timeout / connection lost after sending: input estimated,
  output charged at the call's full ``max_tokens`` (the provider
  may have generated and billed it), estimated=1, never refunded.
- HTTP error (incl. 429/5xx): billing state is ambiguous, so the
  same conservative estimate is charged. The per-provider refund
  whitelist (providers whose error codes provably mean "not
  billed") starts EMPTY and an entry may only be added after that
  provider's error semantics are verified live — no shared
  status-code guessing.
- Connect failure before anything was sent: nothing was billed,
  recorded as a zero row with status ``not_sent`` so request
  counts stay auditable without inventing tokens.
- ``request_id`` is unique per HTTP attempt; INSERT OR IGNORE
  makes a double-record of the same attempt a no-op (one request,
  one row — failover attempts are distinct requests, distinct
  rows).

Attribution rides a contextvar set by the caller that knows the
letter/device (replies loop, consolidation, backfill); chain is
overridden by review/crisis/consolidation/embedding entry points.
Unattributed traffic (eval judge, admin probes) lands under
``system:unattributed`` so the wallet total has no blind spot.

Batch 2 wires the caps into live paths (gate_optional below):
optional chains (consolidation, embedding incl. query/backfill,
exploration slots) and failover attempts from the second provider
on are pre-checked and reserved against the letter tier line
(40k consolidation / 50k embedding+exploration / 60k failover)
and the per-user daily line (250k), all hot-tunable in admin
settings (wallet.*). Required calls (generation/review first
provider) and crisis_exempt are NEVER gated — accounting only —
so wallet defense cannot become an availability single point.
Counting failure (DB error, unresolved/system identity) pauses
optional/failover only and raises an aggregate alert counter.
A ledger write failure never breaks the model call; it is
counted in violation_stats.
"""
import contextlib
import contextvars
import logging
import math
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from . import database

logger = logging.getLogger(__name__)

CHAINS = ("generation", "review", "consolidation", "embedding",
          "crisis_exempt")

# Prices per 1M tokens (input, output, currency), only where the
# figure was verified against the provider's public pricing
# (2026-12-24). Unknown model -> estimated_cost NULL, never 0:
# "unknown price" must not masquerade as "free" in cost reports.
PRICING_VERSION = "2026-12-24.1"
_PRICING: dict[tuple[str, str], tuple[float, float, str]] = {
    ("siliconflow", "BAAI/bge-m3"): (0.0, 0.0, "CNY"),
    ("siliconflow", "Qwen/Qwen3-Embedding-0.6B"): (0.07, 0.0, "CNY"),
    ("siliconflow", "Qwen/Qwen3-Embedding-4B"): (0.14, 0.0, "CNY"),
    ("deepinfra", "BAAI/bge-m3"): (0.010, 0.0, "USD"),
    ("deepinfra", "Qwen/Qwen3-Embedding-4B"): (0.020, 0.0, "USD"),
    ("deepinfra", "deepseek-ai/DeepSeek-V3"): (0.32, 0.89, "USD"),
}

# Providers whose HTTP error codes provably mean "not billed".
# Empty by design (see module docstring); add per-provider only
# after live verification of that provider's error semantics.
REFUND_WHITELIST: dict[str, frozenset[int]] = {}

LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS token_usage_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    principal_key TEXT NOT NULL,
    device_id TEXT,
    letter_id INTEGER,
    day TEXT NOT NULL,
    chain TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    total_tokens INTEGER NOT NULL,
    provider_total_tokens INTEGER,
    estimated INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    estimated_cost REAL,
    currency TEXT,
    pricing_version TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_token_usage_day
    ON token_usage_ledger (day);
CREATE INDEX IF NOT EXISTS idx_token_usage_principal_day
    ON token_usage_ledger (principal_key, day);
CREATE INDEX IF NOT EXISTS idx_token_usage_letter
    ON token_usage_ledger (letter_id);
"""

# Batch 1B aggregates + reservations. Daily/letter totals are the
# cap口径 (crisis_exempt excluded, kept in its own column);
# reserved_tokens is in-flight only, never in total. Site daily
# carries NO personal identifier: account deletion removes the
# personal rows and never decrements the site total, so a spammer
# cannot erase the wallet bill by deleting the account.
# estimated cost is split verified/uncertain: estimated=1 rows
# (heuristic split) land in cost_estimated, never presented as a
# verified bill (three-reviewer P2).
AGG_DDL = """
CREATE TABLE IF NOT EXISTS token_usage_daily (
    principal_key TEXT NOT NULL,
    day TEXT NOT NULL,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    crisis_exempt_tokens INTEGER NOT NULL DEFAULT 0,
    optional_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_tokens INTEGER NOT NULL DEFAULT 0,
    letters INTEGER NOT NULL DEFAULT 0,
    degraded_count INTEGER NOT NULL DEFAULT 0,
    cost_verified REAL NOT NULL DEFAULT 0,
    cost_estimated REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (principal_key, day)
);
CREATE TABLE IF NOT EXISTS letter_usage_budget (
    letter_id INTEGER PRIMARY KEY,
    principal_key TEXT NOT NULL,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    crisis_exempt_tokens INTEGER NOT NULL DEFAULT 0,
    degraded_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS token_usage_reservation (
    reservation_id TEXT PRIMARY KEY,
    principal_key TEXT NOT NULL,
    device_id TEXT,
    letter_id INTEGER,
    day TEXT NOT NULL,
    chain TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    tier_cap INTEGER,
    reserved_input_tokens INTEGER NOT NULL,
    reserved_output_tokens INTEGER NOT NULL,
    reserved_total_tokens INTEGER NOT NULL,
    actual_total_tokens INTEGER,
    status TEXT NOT NULL DEFAULT 'reserved',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    settled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_token_usage_reservation_status
    ON token_usage_reservation (status, expires_at);
CREATE TABLE IF NOT EXISTS token_usage_site_daily (
    day TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    chain TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    requests INTEGER NOT NULL DEFAULT 0,
    estimated_count INTEGER NOT NULL DEFAULT 0,
    estimated_cost REAL NOT NULL DEFAULT 0,
    cost_verified REAL NOT NULL DEFAULT 0,
    cost_estimated REAL NOT NULL DEFAULT 0,
    currency TEXT,
    PRIMARY KEY (day, provider, model, chain)
);
"""

OPTIONAL_CHAINS = ("consolidation", "embedding")
# Longest provider HTTP timeout in llm.py is 90s; a reservation
# must outlive it plus settle slack, or reclaim could charge a
# still-in-flight request (reviewer P2).
MAX_HTTP_TIMEOUT_SECONDS = 90
MIN_RESERVATION_TTL_SECONDS = MAX_HTTP_TIMEOUT_SECONDS + 300


class OptionalCallPaused(RuntimeError):
    """Optional/failover call paused by wallet cap or counting
    failure. Callers degrade (consolidation -> pending, embedding
    -> keyword fallback / backfill skip, failover -> stop), never
    fail the required reply path. ``reason`` is cap |
    counting_failure | unresolved | system."""

    def __init__(self, reason: str):
        super().__init__(f"optional call paused: {reason}")
        self.reason = reason


class UsageAccountingError(RuntimeError):
    """Reservation accounting failed (DB error). Batch 2 treats
    this as counting-failure: optional/failover paused, required
    calls unaffected. Distinct from a cap refusal (None)."""

_ctx: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "usage_attribution", default={})

# Sentinel distinguishing "argument not passed" (keep outer value)
# from an explicit None (clear the outer value). Without it a
# mixed-device backfill passing device_id=None would inherit a
# stale device/letter from an enclosing context and charge the
# wrong user (Gemini PR28 P1-1).
_UNSET = object()


@contextlib.contextmanager
def usage_context(chain=_UNSET, device_id=_UNSET, letter_id=_UNSET):
    """Merge attribution for the enclosed model calls. Inner
    contexts override single fields (e.g. review inside a letter's
    generation context keeps device/letter, changes chain).
    Passing a field explicitly as None clears the outer value."""
    merged = dict(_ctx.get())
    if chain is not _UNSET:
        merged["chain"] = chain
    if device_id is not _UNSET:
        merged["device_id"] = device_id
    if letter_id is not _UNSET:
        merged["letter_id"] = letter_id
    token = _ctx.set(merged)
    try:
        yield
    finally:
        _ctx.reset(token)


def set_attribution(chain: str | None = None,
                    device_id: str | None = None,
                    letter_id: int | None = None) -> None:
    """Replace attribution wholesale (per-letter loop entry)."""
    _ctx.set({"chain": chain, "device_id": device_id,
              "letter_id": letter_id})


def clear_attribution() -> None:
    _ctx.set({})


def snapshot_attribution():
    """Capture current attribution; pass the token to
    restore_attribution() to reinstate it exactly (instead of
    clearing, which would destroy an outer caller's context)."""
    return _ctx.set(dict(_ctx.get()))


def restore_attribution(token) -> None:
    _ctx.reset(token)


def new_request_id() -> str:
    return uuid.uuid4().hex


_CJK = re.compile(
    r"[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]")


def estimate_tokens(text: str) -> int:
    """Character heuristic: CJK 1/char, rest 4 chars per token
    rounded up. Approximation only — not a guaranteed upper
    bound on any provider's tokenizer."""
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    rest = len(text) - cjk
    return cjk + math.ceil(rest / 4)


def _principal_key(device_id: str | None) -> str:
    if not device_id:
        return "system:unattributed"
    try:
        with database.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM users WHERE device_id = ?",
                (device_id,)).fetchone()
    except Exception:
        # Lookup failed: do NOT silently downgrade a possibly
        # registered account to the anonymous dev: bucket (that
        # would split its usage across two principals). Mark it
        # unresolved so the blind spot is visible and countable.
        logger.exception("principal lookup failed")
        return f"unresolved:{device_id}"
    # Registered: acct:<bound device id> (one email one device,
    # no account_id; never the email itself). Anonymous: dev:<id>.
    return f"acct:{device_id}" if row else f"dev:{device_id}"


def _cost(provider: str, model: str | None, input_tokens: int,
          output_tokens: int) -> tuple[float | None, str | None]:
    price = _PRICING.get((provider, model or ""))
    if price is None:
        return None, None
    in_price, out_price, currency = price
    return (input_tokens * in_price + output_tokens * out_price) / 1e6, currency


def _usage_parts(usage: object, *, embedding: bool = False
                 ) -> tuple[int | None, int | None, int | None]:
    """(input, output, provider_total), None for anything the
    provider did not report. A missing side is never silently
    zero for chat: the caller derives it from provider_total
    when possible, else fills it with the character heuristic
    and marks the row estimated. Embeddings genuinely have
    zero output, so a lone input/total there is complete."""
    if not isinstance(usage, dict):
        return None, None, None
    def _int(*keys):
        for k in keys:
            v = usage.get(k)
            # bool is an int subclass; NaN/inf would crash int()
            # and lose the whole ledger row (Gemini PR28 P2-2).
            if (isinstance(v, (int, float))
                    and not isinstance(v, bool)
                    and math.isfinite(v) and v >= 0):
                return int(v)
        return None
    inp = _int("prompt_tokens", "input_tokens")
    out = _int("completion_tokens", "output_tokens")
    total = _int("total_tokens")
    if embedding:
        # Output is genuinely zero; a lone total is the input.
        if inp is None and total is not None:
            inp = total
        if out is None:
            out = 0
    # Chat lone total: both sides stay unknown (splitting it as
    # input would price output at the input rate); the caller
    # keeps total as the budget figure and heuristic-fills the
    # split under estimated=1.
    return inp, out, total


def normalize_usage(usage: object, *,
                    total_as_input: bool = False
                    ) -> tuple[int, int] | None:
    """Complete (input, output) from an OpenAI-compatible usage
    object, or None when absent/incomplete/unusable."""
    inp, out, _total = _usage_parts(usage, embedding=total_as_input)
    if inp is None or out is None:
        return None
    return inp, out


def _insert(conn, params):
    return conn.execute(
        "INSERT OR IGNORE INTO token_usage_ledger"
        " (request_id, principal_key, device_id, letter_id,"
        "  day, chain, provider, model, input_tokens,"
        "  output_tokens, total_tokens, provider_total_tokens,"
        "  estimated, status, estimated_cost, currency,"
        "  pricing_version, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", params)


def record(request_id: str, *, provider: str, model: str | None,
           chain_default: str, input_text: str, max_tokens: int,
           usage: object = None, output_text: str = "",
           status: str = "success", http_status: int | None = None,
           reservation_id: str | None = None,
           ) -> bool:
    """Write the single ledger row for one HTTP attempt.

    status: success | timeout | transport_error | http_error |
    bad_body | not_sent. Never raises into the model call path.
    Returns True when a row was inserted (False on duplicate
    request_id or write failure)."""
    try:
        ctx = _ctx.get()
        chain = ctx.get("chain") or chain_default
        if chain not in CHAINS:
            chain = chain_default
        device_id = ctx.get("device_id")
        letter_id = ctx.get("letter_id")

        provider_total = None
        if status == "not_sent":
            input_tokens = output_tokens = 0
            estimated = 0
        elif status == "http_error" and http_status in (
                REFUND_WHITELIST.get(provider) or ()):
            input_tokens = output_tokens = 0
            estimated = 0
            status = "http_error_refunded"
        else:
            inp, out, provider_total = _usage_parts(
                usage, embedding=(chain == "embedding")) \
                if status in ("success", "bad_body") \
                else (None, None, None)
            estimated = 0
            # One reported side + reported total: the other side
            # is exact arithmetic, not an estimate. A total
            # smaller than the reported side is inconsistent —
            # fall through to the heuristic and flag estimated.
            if provider_total is not None:
                if inp is None and out is not None \
                        and provider_total >= out:
                    inp = provider_total - out
                elif out is None and inp is not None \
                        and provider_total >= inp:
                    out = provider_total - inp
            if inp is None:
                inp = estimate_tokens(input_text)
                estimated = 1
            if out is None:
                # success: heuristic on the actual output text.
                # bad_body/timeout/transport/http_error: the
                # provider may have generated (and billed) up to
                # max_tokens, so charge that in full.
                out = estimate_tokens(output_text) \
                    if status == "success" \
                    else max(0, int(max_tokens))
                estimated = 1
            input_tokens, output_tokens = inp, out
            if provider_total is not None and \
                    input_tokens + output_tokens != provider_total:
                # Split disagrees with the provider's own total
                # (total-only heuristic split, or inconsistent
                # report): keep the raw total, flag the split —
                # and therefore estimated_cost — as uncertain.
                estimated = 1
        # Budget figure: provider's accurate total when it is
        # the larger known quantity, but never below the known
        # split sum — an inconsistent report (total < reported
        # input) must not shrink the budget below consumption
        # already known (ChatGPT PR28 round-3 P1). The raw
        # provider total stays in provider_total_tokens.
        total = max(provider_total, input_tokens + output_tokens) \
            if provider_total is not None \
            else input_tokens + output_tokens
        cost, currency = _cost(provider, model, input_tokens,
                               output_tokens)
        now = datetime.now(timezone.utc)
        principal = _principal_key(device_id)
        day = now.strftime("%Y-%m-%d")
        params = (request_id, principal, device_id,
                  letter_id, day, chain,
                  provider, model, input_tokens, output_tokens, total,
                  provider_total, estimated, status, cost, currency,
                  PRICING_VERSION,
                  now.isoformat())
        with database.connect() as conn:
            _ensure_agg_tables(conn)
            # Ledger row + aggregates (+ reservation settle) in ONE
            # short transaction: aggregates can never drift from
            # the ledger, and a duplicate request_id adds nothing.
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = None
                if reservation_id:
                    row = conn.execute(
                        "SELECT * FROM token_usage_reservation"
                        " WHERE reservation_id=?",
                        (reservation_id,)).fetchone()
                if row is not None:
                    # Reservation row is the settlement attribution
                    # for ALL statuses (reserved/estimated_timeout/
                    # settled/released): merge or UTC-midnight
                    # during the HTTP call must not split deduct
                    # vs actual across principals/days (ChatGPT
                    # 1B P1-01). Actual provider/model/chain stay
                    # (failover may differ from the reservation).
                    principal = row["principal_key"]
                    day = row["day"]
                    letter_id = row["letter_id"]
                    device_id = row["device_id"]
                    params = (request_id, principal, device_id,
                              letter_id, day, chain,
                              provider, model, input_tokens,
                              output_tokens, total,
                              provider_total, estimated, status,
                              cost, currency, PRICING_VERSION,
                              now.isoformat())
                try:
                    cur = _insert(conn, params)
                except sqlite3.OperationalError as exc:
                    conn.execute("ROLLBACK")
                    if "provider_total_tokens" in str(exc):
                        try:
                            conn.execute(
                                "ALTER TABLE token_usage_ledger"
                                " ADD COLUMN provider_total_tokens"
                                " INTEGER")
                        except sqlite3.OperationalError as alter_exc:
                            if "duplicate column" not in str(
                                    alter_exc):
                                raise
                    elif "no such table" in str(exc):
                        conn.executescript(LEDGER_DDL)
                    else:
                        raise
                    conn.execute("BEGIN IMMEDIATE")
                    cur = _insert(conn, params)
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    return False
                # letters counts a letter once, on its first ledger
                # row — retries/cross-day reruns never recount.
                letters_delta = 0
                if letter_id is not None:
                    n = conn.execute(
                        "SELECT COUNT(*) FROM token_usage_ledger"
                        " WHERE letter_id=?", (letter_id,)).fetchone()[0]
                    letters_delta = 1 if n == 1 else 0
                if reservation_id:
                    if row is not None and row["status"] == "reserved":
                        _deduct_reserved(
                            conn, row["principal_key"], row["day"],
                            row["letter_id"],
                            row["reserved_total_tokens"])
                        conn.execute(
                            "UPDATE token_usage_reservation SET"
                            " status='settled', actual_total_tokens=?,"
                            " settled_at=? WHERE reservation_id=?",
                            (total, now.isoformat(), reservation_id))
                    elif row is not None and \
                            row["status"] == "estimated_timeout":
                        # Reclaim already charged the reserved
                        # amount under the RESERVATION's original
                        # principal/day/letter/chain/provider/model;
                        # the delta must land on that same
                        # attribution, not the late call's — across
                        # UTC midnight or an anonymous merge the
                        # late attribution would strand reserved on
                        # the old row and book a negative delta on
                        # the new one (Gemini/ChatGPT 1B P1).
                        conn.execute(
                            "UPDATE token_usage_reservation SET"
                            " status='settled', actual_total_tokens=?,"
                            " settled_at=? WHERE reservation_id=?",
                            (total, now.isoformat(), reservation_id))
                        _agg_add(
                            conn, principal_key=row["principal_key"],
                            day=row["day"],
                            letter_id=row["letter_id"],
                            chain=row["chain"],
                            total_delta=total
                            - row["reserved_total_tokens"],
                            input_delta=input_tokens
                            - row["reserved_input_tokens"],
                            output_delta=output_tokens
                            - row["reserved_output_tokens"],
                            estimated=estimated, cost=cost,
                            currency=currency,
                            provider=row["provider"],
                            model=row["model"], request_delta=1,
                            estimated_delta=(
                                total if estimated else 0)
                            - row["reserved_total_tokens"],
                            estimated_count_delta=(
                                1 if estimated else 0) - 1)
                        if letters_delta:
                            _agg_add(
                                conn, principal_key=principal,
                                day=day, letter_id=None, chain=chain,
                                total_delta=0,
                                letters_delta=letters_delta)
                        conn.execute("COMMIT")
                        return True
                    elif row is not None and \
                            row["status"] == "settled":
                        # Already aggregated by settle(); this
                        # ledger row must not recount (Gemini P2).
                        if letters_delta:
                            _agg_add(
                                conn, principal_key=principal,
                                day=day, letter_id=None, chain=chain,
                                total_delta=0,
                                letters_delta=letters_delta)
                        conn.execute("COMMIT")
                        return True
                    elif row is not None and \
                            row["status"] == "released":
                        # Released on not-sent evidence, yet a
                        # ledger row arrived: nothing was ever
                        # charged, so fall through and charge the
                        # full total once (no double count).
                        pass
                _agg_add(conn, principal_key=principal, day=day,
                         letter_id=letter_id, chain=chain,
                         total_delta=total, input_delta=input_tokens,
                         output_delta=output_tokens,
                         estimated=estimated, cost=cost,
                         currency=currency, provider=provider,
                         model=model, request_delta=1,
                         letters_delta=letters_delta)
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
                raise
        if principal.startswith("unresolved:"):
            # Independent bucket + alert counter; never silently
            # folded into a personal cap (reviewer P2).
            with contextlib.suppress(Exception):
                database.record_violation(
                    "usage_unresolved_principal")
        return True
    except Exception:
        logger.exception("usage ledger write failed (provider=%s)",
                         provider)
        try:
            database.record_violation("usage_ledger_write_failed")
        except Exception:
            pass
        return False


# ------------------------------------------------------------------
# Batch 1B: aggregates + reserve/settle mechanism (no live caps)
# ------------------------------------------------------------------

def _ensure_agg_tables(conn) -> None:
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN"
        " ('token_usage_daily','letter_usage_budget',"
        "  'token_usage_reservation','token_usage_site_daily')")}
    if len(names) < 4:
        # executescript implicitly commits; callers invoke this
        # BEFORE BEGIN IMMEDIATE, never inside a transaction.
        conn.executescript(AGG_DDL)


def ensure_tables() -> None:
    with database.connect() as conn:
        _ensure_agg_tables(conn)


def _agg_add(conn, *, principal_key, day, letter_id, chain,
             total_delta, input_delta=0, output_delta=0,
             estimated=0, cost=None, currency=None, provider=None,
             model=None, request_delta=0, letters_delta=0,
             degraded_delta=0, estimated_delta=None,
             estimated_count_delta=None):
    """Add (or, with negative deltas, adjust) aggregates. Caller
    owns the transaction. Crisis counts site-wide and in its own
    column, never in the cap total. unresolved:/system: buckets
    aggregate under their own principal_key — visible, alertable,
    never merged into a personal cap."""
    crisis = chain == "crisis_exempt"
    cap_delta = 0 if crisis else total_delta
    crisis_delta = total_delta if crisis else 0
    optional_delta = total_delta if (
        chain in OPTIONAL_CHAINS and not crisis) else 0
    # estimated_delta overrides the naive total_delta rule for
    # late-settle corrections: reclaim already booked the reserved
    # amount as estimated, so the correction must land estimated_
    # tokens at (actual if estimated else 0), not just add delta.
    est_delta = estimated_delta if estimated_delta is not None \
        else (total_delta if estimated else 0)
    cost_v = cost if (cost is not None and not estimated) else 0.0
    cost_e = cost if (cost is not None and estimated) else 0.0
    conn.execute(
        "INSERT INTO token_usage_daily (principal_key, day,"
        " total_tokens, crisis_exempt_tokens, optional_tokens,"
        " estimated_tokens, letters, degraded_count, cost_verified,"
        " cost_estimated) VALUES (?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(principal_key, day) DO UPDATE SET"
        " total_tokens=total_tokens+excluded.total_tokens,"
        " crisis_exempt_tokens=crisis_exempt_tokens"
        "  +excluded.crisis_exempt_tokens,"
        " optional_tokens=optional_tokens+excluded.optional_tokens,"
        " estimated_tokens=estimated_tokens+excluded.estimated_tokens,"
        " letters=letters+excluded.letters,"
        " degraded_count=degraded_count+excluded.degraded_count,"
        " cost_verified=cost_verified+excluded.cost_verified,"
        " cost_estimated=cost_estimated+excluded.cost_estimated",
        (principal_key, day, cap_delta, crisis_delta, optional_delta,
         est_delta, letters_delta, degraded_delta, cost_v, cost_e))
    if letter_id is not None:
        conn.execute(
            "INSERT INTO letter_usage_budget (letter_id,"
            " principal_key, total_tokens, crisis_exempt_tokens,"
            " degraded_count, updated_at) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(letter_id) DO UPDATE SET"
            " principal_key=excluded.principal_key,"
            " total_tokens=total_tokens+excluded.total_tokens,"
            " crisis_exempt_tokens=crisis_exempt_tokens"
            "  +excluded.crisis_exempt_tokens,"
            " degraded_count=degraded_count+excluded.degraded_count,"
            " updated_at=excluded.updated_at",
            (letter_id, principal_key, cap_delta, crisis_delta,
             degraded_delta, datetime.now(timezone.utc).isoformat()))
    if provider is not None:
        conn.execute(
            "INSERT INTO token_usage_site_daily (day, provider,"
            " model, chain, input_tokens, output_tokens,"
            " total_tokens, requests, estimated_count,"
            " estimated_cost, cost_verified, cost_estimated,"
            " currency) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(day, provider, model, chain) DO UPDATE SET"
            " input_tokens=input_tokens+excluded.input_tokens,"
            " output_tokens=output_tokens+excluded.output_tokens,"
            " total_tokens=total_tokens+excluded.total_tokens,"
            " requests=requests+excluded.requests,"
            " estimated_count=estimated_count+excluded.estimated_count,"
            " estimated_cost=estimated_cost+excluded.estimated_cost,"
            " cost_verified=cost_verified+excluded.cost_verified,"
            " cost_estimated=cost_estimated+excluded.cost_estimated",
            (day, provider, model or "", chain, input_delta,
             output_delta, total_delta, request_delta,
             estimated_count_delta
             if estimated_count_delta is not None
             else (1 if (estimated and request_delta) else 0),
             cost or 0.0, cost_v, cost_e, currency))


def _deduct_reserved(conn, principal_key, day, letter_id, amount):
    conn.execute(
        "UPDATE token_usage_daily SET reserved_tokens="
        " MAX(0, reserved_tokens-?) WHERE principal_key=? AND day=?",
        (amount, principal_key, day))
    if letter_id is not None:
        conn.execute(
            "UPDATE letter_usage_budget SET reserved_tokens="
            " MAX(0, reserved_tokens-?), updated_at=?"
            " WHERE letter_id=?",
            (amount, datetime.now(timezone.utc).isoformat(), letter_id))


def reserve(*, principal_key, device_id=None, letter_id=None,
            chain, provider=None, model=None, reserve_input=0,
            reserve_output=0, tier_cap=None, daily_cap=None,
            ttl_seconds=900, day=None) -> str | None:
    """Atomically reserve projected tokens against letter tier_cap
    and daily_cap (either may be None = no cap check that side).
    Short transaction only — caller sends HTTP after this returns,
    settles after the response. Returns reservation_id, or None
    on cap refusal. Raises UsageAccountingError on DB failure
    (Batch 2: optional paused). unresolved:/system: principals
    cannot reserve: identity unknown must not bypass a personal
    cap, and system traffic is not cap-gated."""
    if chain == "crisis_exempt":
        # Crisis replies are never cap-gated; reserving one is a
        # programming error, not a refusal the caller could mistake
        # for "do not send" (ChatGPT 1B P1).
        raise ValueError("crisis_exempt must not reserve")
    if principal_key.startswith(("unresolved:", "system:")):
        return None
    amount = max(0, int(reserve_input)) + max(0, int(reserve_output))
    ttl = max(int(ttl_seconds), MIN_RESERVATION_TTL_SECONDS)
    now = datetime.now(timezone.utc)
    day = day or now.strftime("%Y-%m-%d")
    rid = uuid.uuid4().hex
    try:
        with database.connect() as conn:
            _ensure_agg_tables(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO token_usage_daily"
                    " (principal_key, day) VALUES (?,?)",
                    (principal_key, day))
                if letter_id is not None:
                    conn.execute(
                        "INSERT OR IGNORE INTO letter_usage_budget"
                        " (letter_id, principal_key, updated_at)"
                        " VALUES (?,?,?)",
                        (letter_id, principal_key, now.isoformat()))
                # Conditional updates are the atomic cap check:
                # concurrent reservers serialize on the write lock
                # and exactly the ones that fit succeed.
                if daily_cap is not None:
                    cur = conn.execute(
                        "UPDATE token_usage_daily SET reserved_tokens="
                        " reserved_tokens+? WHERE principal_key=?"
                        " AND day=? AND total_tokens+reserved_tokens+?"
                        " <= ?",
                        (amount, principal_key, day, amount, daily_cap))
                    if cur.rowcount == 0:
                        conn.execute("ROLLBACK")
                        return None
                else:
                    conn.execute(
                        "UPDATE token_usage_daily SET reserved_tokens="
                        " reserved_tokens+? WHERE principal_key=?"
                        " AND day=?", (amount, principal_key, day))
                if letter_id is not None:
                    if tier_cap is not None:
                        cur = conn.execute(
                            "UPDATE letter_usage_budget SET"
                            " reserved_tokens=reserved_tokens+?,"
                            " updated_at=? WHERE letter_id=? AND"
                            " total_tokens+reserved_tokens+? <= ?",
                            (amount, now.isoformat(), letter_id,
                             amount, tier_cap))
                        if cur.rowcount == 0:
                            conn.execute("ROLLBACK")
                            return None
                    else:
                        conn.execute(
                            "UPDATE letter_usage_budget SET"
                            " reserved_tokens=reserved_tokens+?,"
                            " updated_at=? WHERE letter_id=?",
                            (amount, now.isoformat(), letter_id))
                conn.execute(
                    "INSERT INTO token_usage_reservation"
                    " (reservation_id, principal_key, device_id,"
                    "  letter_id, day, chain, provider, model,"
                    "  tier_cap, reserved_input_tokens,"
                    "  reserved_output_tokens, reserved_total_tokens,"
                    "  status, created_at, expires_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'reserved',?,?)",
                    (rid, principal_key, device_id, letter_id, day,
                     chain, provider, model, tier_cap,
                     max(0, int(reserve_input)),
                     max(0, int(reserve_output)), amount,
                     now.isoformat(),
                     (now + timedelta(seconds=ttl)).isoformat()))
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
                raise
    except UsageAccountingError:
        raise
    except Exception as exc:
        raise UsageAccountingError(str(exc)) from exc
    return rid


def _settle_in_txn(conn, row, actual_total, actual_input,
                   actual_output, estimated, cost, currency):
    """Settle a reservation row inside caller's transaction.
    Returns True if this call transitioned it. Expired-race rule:
    a reservation already reclaimed as estimated_timeout had its
    reserved amount charged to totals; a late settle adjusts by
    (actual - reserved) only — reserved is never deducted twice
    and actual usage always lands in full."""
    status = row["status"]
    if status in ("settled", "released"):
        return False
    now = datetime.now(timezone.utc).isoformat()
    if status == "reserved":
        # Even past expires_at: reclaim has not run, so settle
        # normally rather than double-charging via reclaim later
        # (status flip here makes reclaim skip it).
        _deduct_reserved(conn, row["principal_key"], row["day"],
                         row["letter_id"], row["reserved_total_tokens"])
        _agg_add(conn, principal_key=row["principal_key"],
                 day=row["day"], letter_id=row["letter_id"],
                 chain=row["chain"], total_delta=actual_total,
                 # None split = unknown: retain the reserved
                 # projection, never book unknown as 0.
                 input_delta=row["reserved_input_tokens"]
                 if actual_input is None else actual_input,
                 output_delta=row["reserved_output_tokens"]
                 if actual_output is None else actual_output,
                 estimated=estimated, cost=cost, currency=currency,
                 provider=row["provider"], model=row["model"])
    elif status == "estimated_timeout":
        delta = actual_total - row["reserved_total_tokens"]
        _agg_add(conn, principal_key=row["principal_key"],
                 day=row["day"], letter_id=row["letter_id"],
                 chain=row["chain"], total_delta=delta,
                 input_delta=0 if actual_input is None
                 else actual_input - row["reserved_input_tokens"],
                 output_delta=0 if actual_output is None
                 else actual_output - row["reserved_output_tokens"],
                 estimated=estimated, cost=cost, currency=currency,
                 provider=row["provider"], model=row["model"],
                 estimated_delta=(actual_total if estimated else 0)
                 - row["reserved_total_tokens"],
                 estimated_count_delta=(1 if estimated else 0) - 1)
    else:
        return False
    conn.execute(
        "UPDATE token_usage_reservation SET status='settled',"
        " actual_total_tokens=?, settled_at=? WHERE reservation_id=?",
        (actual_total, now, row["reservation_id"]))
    return True


def settle(reservation_id, actual_total, *, actual_input=None,
           actual_output=None, estimated=0, cost=None,
           currency=None) -> bool:
    """Settle without a ledger row (standalone mechanism use).
    When the HTTP exit records the ledger row, pass
    reservation_id to record() instead — it settles in the same
    transaction and aggregates count once. Idempotent."""
    with database.connect() as conn:
        _ensure_agg_tables(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM token_usage_reservation"
                " WHERE reservation_id=?", (reservation_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False
            done = _settle_in_txn(conn, row, int(actual_total),
                                  actual_input, actual_output,
                                  estimated, cost, currency)
            conn.execute("COMMIT")
            return done
        except BaseException:
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK")
            raise


def release(reservation_id, *, not_sent=False) -> bool:
    """Release a reservation ONLY with not-sent evidence (local
    pre-check failed / connect-before-send / provider-confirmed
    not billed). Ambiguous failures settle with the conservative
    estimate instead — never release on a guess."""
    if not not_sent:
        return False
    with database.connect() as conn:
        _ensure_agg_tables(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM token_usage_reservation"
                " WHERE reservation_id=?", (reservation_id,)).fetchone()
            if row is None or row["status"] != "reserved":
                conn.execute("ROLLBACK")
                return False
            _deduct_reserved(conn, row["principal_key"], row["day"],
                             row["letter_id"],
                             row["reserved_total_tokens"])
            conn.execute(
                "UPDATE token_usage_reservation SET"
                " status='released', settled_at=?"
                " WHERE reservation_id=?",
                (datetime.now(timezone.utc).isoformat(),
                 reservation_id))
            conn.execute("COMMIT")
            return True
        except BaseException:
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK")
            raise


def reclaim_expired(now=None) -> int:
    """Orphan recovery: expired reserved rows (crash between
    reserve and settle; request may have been sent and billed)
    are conservatively settled at the reserved amount as
    estimated_timeout — never released, so crashing cannot
    bypass the cap, and never left occupying reserved forever.
    Run at startup and each scheduler pass. A late settle()
    afterwards adjusts to actual (see _settle_in_txn)."""
    now = now or datetime.now(timezone.utc)
    count = 0
    with database.connect() as conn:
        _ensure_agg_tables(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT * FROM token_usage_reservation"
                " WHERE status='reserved' AND expires_at < ?",
                (now.isoformat(),)).fetchall()
            for row in rows:
                _deduct_reserved(conn, row["principal_key"],
                                 row["day"], row["letter_id"],
                                 row["reserved_total_tokens"])
                _agg_add(conn, principal_key=row["principal_key"],
                         day=row["day"], letter_id=row["letter_id"],
                         chain=row["chain"],
                         total_delta=row["reserved_total_tokens"],
                         input_delta=row["reserved_input_tokens"],
                         output_delta=row["reserved_output_tokens"],
                         estimated=1, provider=row["provider"],
                         model=row["model"],
                         # Provisional estimated request; late
                         # exact settle rolls this back (-1).
                         estimated_count_delta=1)
                conn.execute(
                    "UPDATE token_usage_reservation SET"
                    " status='estimated_timeout', settled_at=?"
                    " WHERE reservation_id=?",
                    (now.isoformat(), row["reservation_id"]))
                count += 1
            conn.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK")
            raise
    return count


# ------------------------------------------------------------------
# Batch 2: live cap gate for optional / failover calls
# ------------------------------------------------------------------

WALLET_DEFAULTS = {
    "wallet.enabled": "1",
    "wallet.tier_consolidation": "40000",
    "wallet.tier_embedding": "50000",
    "wallet.tier_failover": "60000",
    "wallet.daily_cap": "250000",
}


def wallet_caps() -> dict:
    """Hot-tunable caps from admin settings; malformed values
    fall back to the frozen defaults rather than disabling or
    zeroing a line silently."""
    caps = {}
    for key, default in WALLET_DEFAULTS.items():
        raw = database.get_setting(key, default)
        if key == "wallet.enabled":
            caps["enabled"] = str(raw).strip() not in ("0", "false", "")
            continue
        try:
            value = int(raw)
            if value <= 0:
                raise ValueError
        except (TypeError, ValueError):
            value = int(default)
        caps[key.split(".", 1)[1]] = value
    return caps


def current_attribution() -> dict:
    return dict(_ctx.get())


def _note_degraded(principal_key, letter_id) -> None:
    """Best-effort degraded counter on daily/letter aggregates;
    a failure here must not mask the pause itself."""
    try:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with database.connect() as conn:
            _ensure_agg_tables(conn)
            conn.execute(
                "INSERT INTO token_usage_daily (principal_key, day,"
                " degraded_count) VALUES (?,?,1) ON CONFLICT"
                " (principal_key, day) DO UPDATE SET"
                " degraded_count=degraded_count+1",
                (principal_key, day))
            if letter_id is not None:
                conn.execute(
                    "UPDATE letter_usage_budget SET"
                    " degraded_count=degraded_count+1"
                    " WHERE letter_id=?", (letter_id,))
    except Exception:
        pass


def _pause(reason, principal_key=None, letter_id=None):
    with contextlib.suppress(Exception):
        database.record_violation(f"wallet_optional_paused_{reason}")
    if principal_key and not principal_key.startswith(
            ("unresolved:", "system:")):
        _note_degraded(principal_key, letter_id)
    raise OptionalCallPaused(reason)


def gate_optional(*, kind, chain, provider=None, model=None,
                  input_text="", max_tokens=0) -> str | None:
    """Pre-check + reserve one optional/failover HTTP attempt.

    kind: consolidation | embedding | failover (tier line).
    Returns reservation_id to pass to record() (settles in the
    same transaction), or None when the wallet gate is disabled
    in settings (kill switch: accounting continues, no reserve).
    Raises OptionalCallPaused on cap refusal, counting failure,
    or unresolved/system identity — optional work pauses,
    required generation/review/crisis never reach this gate."""
    if chain == "crisis_exempt":
        return None  # crisis is exempt from every cap, always
    try:
        caps = wallet_caps()
    except Exception:
        _pause("counting_failure")
    if not caps["enabled"]:
        return None
    ctx = _ctx.get()
    device_id = ctx.get("device_id")
    letter_id = ctx.get("letter_id")
    try:
        principal = _principal_key(device_id)
    except Exception:
        _pause("counting_failure")
    if principal.startswith("unresolved:"):
        _pause("unresolved", principal, letter_id)
    if principal.startswith("system:"):
        _pause("system", principal, letter_id)
    tier = {"consolidation": caps["tier_consolidation"],
            "embedding": caps["tier_embedding"],
            "failover": caps["tier_failover"]}[kind]
    try:
        rid = reserve(
            principal_key=principal, device_id=device_id,
            letter_id=letter_id, chain=chain, provider=provider,
            model=model, reserve_input=estimate_tokens(input_text),
            reserve_output=max(0, int(max_tokens)),
            tier_cap=tier, daily_cap=caps["daily_cap"])
    except UsageAccountingError:
        _pause("counting_failure", principal, letter_id)
    if rid is None:
        _pause("cap", principal, letter_id)
    return rid


def _pause_stats_only(principal_key, letter_id) -> None:
    """Cap-blocked exploration: same aggregate stats as a
    paused optional call, without raising."""
    with contextlib.suppress(Exception):
        database.record_violation("wallet_optional_paused_cap")
    _note_degraded(principal_key, letter_id)


def exploration_allowed(device_id, letter_id=None) -> bool:
    """Exploration slots are optional injection (50k tier):
    allowed only while letter and daily totals (incl. in-flight
    reservations) stay under their lines. Counting failure or
    unresolved identity -> no exploration (required recall and
    reply generation are unaffected)."""
    try:
        caps = wallet_caps()
        if not caps["enabled"]:
            return True
        principal = _principal_key(device_id)
        if principal.startswith(("unresolved:", "system:")):
            with contextlib.suppress(Exception):
                database.record_violation(
                    "wallet_optional_paused_unresolved"
                    if principal.startswith("unresolved:")
                    else "wallet_optional_paused_system")
            return False
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with database.connect() as conn:
            _ensure_agg_tables(conn)
            row = conn.execute(
                "SELECT total_tokens+reserved_tokens AS used"
                " FROM token_usage_daily WHERE principal_key=?"
                " AND day=?", (principal, day)).fetchone()
            if row is not None and row["used"] >= caps["daily_cap"]:
                _pause_stats_only(principal, letter_id)
                return False
            if letter_id is not None:
                row = conn.execute(
                    "SELECT total_tokens+reserved_tokens AS used"
                    " FROM letter_usage_budget WHERE letter_id=?",
                    (letter_id,)).fetchone()
                if row is not None and \
                        row["used"] >= caps["tier_embedding"]:
                    _pause_stats_only(principal, letter_id)
                    return False
        return True
    except Exception:
        with contextlib.suppress(Exception):
            database.record_violation(
                "wallet_optional_paused_counting_failure")
        return False


def merge_principal_in_txn(conn, source_device_id, target_device_id):
    """Anonymous->account merge inside merge_device_data's
    transaction: settled aggregates AND unsettled reservations
    move to the target principal; ledger rows re-attribute.
    Idempotent (source rows are gone after the first run).
    Site daily is identifier-free and untouched."""
    _ensure_agg_tables(conn)
    target = _principal_key_for(conn, target_device_id)
    sources = [s for s in (f"dev:{source_device_id}",
                           f"acct:{source_device_id}",
                           f"unresolved:{source_device_id}")
               if s != target]
    if not sources:
        return
    marks = ",".join("?" * len(sources))
    for row in conn.execute(
            f"SELECT * FROM token_usage_daily WHERE principal_key"
            f" IN ({marks})", sources).fetchall():
        conn.execute(
            "INSERT INTO token_usage_daily (principal_key, day,"
            " total_tokens, reserved_tokens, crisis_exempt_tokens,"
            " optional_tokens, estimated_tokens, letters,"
            " degraded_count, cost_verified, cost_estimated)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(principal_key, day) DO UPDATE SET"
            " total_tokens=total_tokens+excluded.total_tokens,"
            " reserved_tokens=reserved_tokens+excluded.reserved_tokens,"
            " crisis_exempt_tokens=crisis_exempt_tokens"
            "  +excluded.crisis_exempt_tokens,"
            " optional_tokens=optional_tokens+excluded.optional_tokens,"
            " estimated_tokens=estimated_tokens"
            "  +excluded.estimated_tokens,"
            " letters=letters+excluded.letters,"
            " degraded_count=degraded_count+excluded.degraded_count,"
            " cost_verified=cost_verified+excluded.cost_verified,"
            " cost_estimated=cost_estimated+excluded.cost_estimated",
            (target, row["day"], row["total_tokens"],
             row["reserved_tokens"], row["crisis_exempt_tokens"],
             row["optional_tokens"], row["estimated_tokens"],
             row["letters"], row["degraded_count"],
             row["cost_verified"], row["cost_estimated"]))
    conn.execute(
        f"DELETE FROM token_usage_daily WHERE principal_key"
        f" IN ({marks})", sources)
    conn.execute(
        f"UPDATE token_usage_reservation SET principal_key=?,"
        f" device_id=? WHERE principal_key IN ({marks})",
        (target, target_device_id, *sources))
    conn.execute(
        f"UPDATE letter_usage_budget SET principal_key=?"
        f" WHERE principal_key IN ({marks})", (target, *sources))
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='token_usage_ledger'").fetchone():
        conn.execute(
            "UPDATE token_usage_ledger SET principal_key=?,"
            " device_id=? WHERE device_id=?",
            (target, target_device_id, source_device_id))


def _principal_key_for(conn, device_id):
    row = conn.execute("SELECT 1 FROM users WHERE device_id=?",
                       (device_id,)).fetchone()
    return f"acct:{device_id}" if row else f"dev:{device_id}"


def delete_principal_in_txn(conn, device_id) -> dict:
    """Account deletion: personal ledger/aggregates/reservations
    die with the account; identifier-free site daily is NOT
    decremented (wallet total cannot be erased by deletion)."""
    _ensure_agg_tables(conn)
    principals = [f"acct:{device_id}", f"dev:{device_id}",
                  f"unresolved:{device_id}"]
    marks = ",".join("?" * len(principals))
    counts = {}
    for table, where, params in (
            ("token_usage_ledger", "device_id=?", (device_id,)),
            ("token_usage_daily",
             f"principal_key IN ({marks})", tuple(principals)),
            ("token_usage_reservation",
             f"principal_key IN ({marks}) OR device_id=?",
             (*principals, device_id)),
            ("letter_usage_budget",
             f"principal_key IN ({marks})", tuple(principals))):
        if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
                " AND name=?", (table,)).fetchone():
            cur = conn.execute(
                f"DELETE FROM {table} WHERE {where}", params)
            counts[table] = cur.rowcount
    return counts
