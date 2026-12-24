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

Batch 1A is accounting only: no caps, no reservations, no
degradation (1B/2). A ledger write failure never breaks the model
call; it is counted in violation_stats for the admin health view.
"""
import contextlib
import contextvars
import logging
import math
import re
import sqlite3
import uuid
from datetime import datetime, timezone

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
        params = (request_id, _principal_key(device_id), device_id,
                  letter_id, now.strftime("%Y-%m-%d"), chain,
                  provider, model, input_tokens, output_tokens, total,
                  provider_total, estimated, status, cost, currency,
                  PRICING_VERSION,
                  now.isoformat())
        with database.connect() as conn:
            try:
                cur = _insert(conn, params)
            except sqlite3.OperationalError as exc:
                if "provider_total_tokens" in str(exc):
                    # Ledger table predates the column and init_db
                    # migration has not run yet in this process.
                    try:
                        conn.execute(
                            "ALTER TABLE token_usage_ledger"
                            " ADD COLUMN provider_total_tokens INTEGER")
                    except sqlite3.OperationalError as alter_exc:
                        # Concurrent process added it first:
                        # duplicate column is success, retry insert.
                        if "duplicate column" not in str(alter_exc):
                            raise
                    cur = _insert(conn, params)
                    return cur.rowcount > 0
                if "no such table" not in str(exc):
                    raise
                # Table is created by database.init_db(); only a
                # not-yet-initialized DB (tests, first boot race)
                # needs the DDL. Running it on every record() put
                # an implicit commit + write-lock churn on the hot
                # path (Gemini PR28 P2-1).
                conn.executescript(LEDGER_DDL)
                cur = _insert(conn, params)
            return cur.rowcount > 0
    except Exception:
        logger.exception("usage ledger write failed (provider=%s)",
                         provider)
        try:
            database.record_violation("usage_ledger_write_failed")
        except Exception:
            pass
        return False
