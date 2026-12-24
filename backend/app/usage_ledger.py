"""Wallet-defense Batch 1A: per-request token usage ledger.

Every actual HTTP request to a model provider (generation, semantic
review, consolidation, embedding, crisis adjudication, and each
failover attempt) writes exactly one row to ``token_usage_ledger``
at the HTTP exit in app/llm.py — never at a higher layer, so
retries/failover cannot escape accounting. Rows carry numbers and
identifiers only: never letter text, prompts, or model output.

Accounting rules (wallet scheme §4, frozen):
- Provider ``usage`` wins when present (estimated=0).
- No usage -> character estimate (CJK 1 char = 1 token, other text
  4 chars = 1 token, rounded up: deliberately over-estimates).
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


@contextlib.contextmanager
def usage_context(chain: str | None = None,
                  device_id: str | None = None,
                  letter_id: int | None = None):
    """Merge attribution for the enclosed model calls. Inner
    contexts override single fields (e.g. review inside a letter's
    generation context keeps device/letter, changes chain)."""
    merged = dict(_ctx.get())
    if chain is not None:
        merged["chain"] = chain
    if device_id is not None:
        merged["device_id"] = device_id
    if letter_id is not None:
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


def new_request_id() -> str:
    return uuid.uuid4().hex


_CJK = re.compile(
    r"[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]")


def estimate_tokens(text: str) -> int:
    """Conservative character estimate: CJK 1/char, rest 4 chars
    per token rounded up. Over-estimating is the safe direction
    for a wallet ledger."""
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
        row = None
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


def normalize_usage(usage: object) -> tuple[int, int] | None:
    """(input, output) from an OpenAI-compatible usage object, or
    None when absent/unusable. Accepts prompt/completion and
    input/output spellings; a lone total is split as input-only
    only for embeddings (output is genuinely zero there) — chat
    callers pass output_known separately via max_tokens estimate
    when this returns None."""
    if not isinstance(usage, dict):
        return None
    def _int(*keys):
        for k in keys:
            v = usage.get(k)
            if isinstance(v, (int, float)) and v >= 0:
                return int(v)
        return None
    inp = _int("prompt_tokens", "input_tokens")
    out = _int("completion_tokens", "output_tokens")
    if inp is None and out is None:
        total = _int("total_tokens")
        if total is None:
            return None
        return total, 0
    return inp or 0, out or 0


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

        if status == "not_sent":
            input_tokens = output_tokens = 0
            estimated = 0
        elif status == "http_error" and http_status in (
                REFUND_WHITELIST.get(provider) or ()):
            input_tokens = output_tokens = 0
            estimated = 0
            status = "http_error_refunded"
        else:
            normalized = normalize_usage(usage) \
                if status in ("success", "bad_body") else None
            if normalized is not None:
                input_tokens, output_tokens = normalized
                estimated = 0
            elif status == "success":
                input_tokens = estimate_tokens(input_text)
                output_tokens = estimate_tokens(output_text)
                estimated = 1
            else:
                # timeout / transport / http_error / bad_body
                # without usage: possibly billed in full.
                input_tokens = estimate_tokens(input_text)
                output_tokens = max(0, int(max_tokens))
                estimated = 1
        total = input_tokens + output_tokens
        cost, currency = _cost(provider, model, input_tokens,
                               output_tokens)
        now = datetime.now(timezone.utc)
        with database.connect() as conn:
            conn.executescript(LEDGER_DDL)
            cur = conn.execute(
                "INSERT OR IGNORE INTO token_usage_ledger"
                " (request_id, principal_key, device_id, letter_id,"
                "  day, chain, provider, model, input_tokens,"
                "  output_tokens, total_tokens, estimated, status,"
                "  estimated_cost, currency, pricing_version,"
                "  created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_id, _principal_key(device_id), device_id,
                 letter_id, now.strftime("%Y-%m-%d"), chain,
                 provider, model, input_tokens, output_tokens, total,
                 estimated, status, cost, currency, PRICING_VERSION,
                 now.isoformat()))
            return cur.rowcount > 0
    except Exception:
        logger.exception("usage ledger write failed (provider=%s)",
                         provider)
        try:
            database.record_violation("usage_ledger_write_failed")
        except Exception:
            pass
        return False
