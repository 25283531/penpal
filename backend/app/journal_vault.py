"""Character Private Vault (Batch 6, 定稿 §8.2/§8.3).

The private object of the four-object journal model, physically
separated from the public side:

- Its own table (character_private_vault), its own DAO (this
  module), and its own encryption key derived from the master key
  file with a vault-specific label — a leak of the ordinary field
  key usage pattern does not directly open vault rows, and vault
  ciphertext is useless to the letter/memory decrypt paths.
- Reply-context assembly (app/context.py, app/journal.py) must
  never import this module. The only readers are the admin review
  flow (metadata only — plaintext is never echoed back) and
  app/journal_guard.py (post-generation leak check).
- Plaintext is never logged, never written to the audit log, and
  never returned by any admin list endpoint.

Ari (AI01) has no private layer: writes for an AI persona are
refused here as well as in app/journal.py.
"""
import base64
import hashlib
import hmac
import sqlite3
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken

from . import crypto
from .characters import BY_ID

KEY_VERSION = 1
_DERIVATION_LABEL = b"slowfriend:character-private-vault:v1"

DDL = """
CREATE TABLE IF NOT EXISTS character_private_vault (
    event_id TEXT PRIMARY KEY,
    character_id TEXT NOT NULL,
    private_truth_enc TEXT NOT NULL,
    key_version INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active','revoked','archived')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_private_vault_char
    ON character_private_vault (character_id, status);
"""


class VaultError(ValueError):
    """Vault validation refusal (operator-safe message)."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect():
    from . import database
    return database.connect()


def _vault_fernet() -> Fernet:
    """Independent derived key: HMAC(master key file bytes, label).
    The master key itself never encrypts vault rows directly."""
    derived = hmac.new(crypto.load_or_create_key(), _DERIVATION_LABEL,
                       hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt_private_truth(plaintext: str) -> str:
    return _vault_fernet().encrypt(
        plaintext.encode("utf-8")).decode("ascii")


def decrypt_private_truth(token: str | bytes) -> str:
    # SQLite TEXT affinity does not stop a BLOB storage class: a
    # token written by a restore/migration tool (or manual edit)
    # can come back as bytes. Normalize instead of crashing with
    # AttributeError outside the fail-closed chain (review P1):
    # a valid BLOB token still decrypts and guards; anything else
    # raises ValueError/InvalidToken for the caller to wrap.
    if isinstance(token, (bytes, bytearray, memoryview)):
        raw = bytes(token)
    elif isinstance(token, str):
        raw = token.encode("ascii")
    else:
        raise ValueError(
            f"vault token has unexpected type: {type(token).__name__}")
    return _vault_fernet().decrypt(raw).decode("utf-8")


def ensure_tables(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or _connect()
    try:
        conn.executescript(DDL)
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def upsert_private_truth(event_id: str, character_id: str,
                         plaintext: str,
                         conn: sqlite3.Connection | None = None) -> dict:
    """Store (or replace, bumping version) the private truth for an
    event, encrypted at write time. Returns metadata only."""
    char = BY_ID.get(character_id)
    if char is None:
        raise VaultError(f"unknown character: {character_id}")
    if char.get("is_ai_persona"):
        raise VaultError(
            "AI persona (Ari) has no private layer")
    text = (plaintext or "").strip()
    if not text:
        raise VaultError("private truth must not be empty")
    if len(text) > 8000:
        raise VaultError("private truth too long")
    now = _now_iso()
    own = conn is None
    conn = conn or _connect()
    try:
        conn.execute(
            "INSERT INTO character_private_vault"
            " (event_id, character_id, private_truth_enc, key_version,"
            "  version, status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 1, 'active', ?, ?)"
            " ON CONFLICT(event_id) DO UPDATE SET"
            "  character_id = excluded.character_id,"
            "  private_truth_enc = excluded.private_truth_enc,"
            "  key_version = excluded.key_version,"
            "  version = character_private_vault.version + 1,"
            "  status = 'active', updated_at = excluded.updated_at",
            (event_id, character_id, encrypt_private_truth(text),
             KEY_VERSION, now, now))
        if own:
            conn.commit()
        row = conn.execute(
            "SELECT event_id, character_id, key_version, version,"
            " status, created_at, updated_at"
            " FROM character_private_vault WHERE event_id = ?",
            (event_id,)).fetchone()
        result = {"exists": True, **dict(row)} if row else {"exists": False}
    finally:
        if own:
            conn.close()
    return result


def set_vault_status(event_id: str, status: str,
                     conn: sqlite3.Connection | None = None) -> None:
    if status not in ("active", "revoked", "archived"):
        raise VaultError(f"bad vault status: {status}")
    own = conn is None
    conn = conn or _connect()
    try:
        conn.execute(
            "UPDATE character_private_vault SET status = ?,"
            " updated_at = ? WHERE event_id = ?",
            (status, _now_iso(), event_id))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def vault_metadata(event_id: str) -> dict:
    """Existence/version/status only — never plaintext, never
    ciphertext. This is all the admin list may show."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT event_id, character_id, key_version, version,"
            " status, created_at, updated_at"
            " FROM character_private_vault WHERE event_id = ?",
            (event_id,)).fetchone()
    if row is None:
        return {"exists": False}
    return {"exists": True, **dict(row)}


def vault_metadata_map(event_ids: list[str]) -> dict[str, dict]:
    if not event_ids:
        return {}
    marks = ",".join("?" * len(event_ids))
    with _connect() as conn:
        rows = conn.execute(
            "SELECT event_id, character_id, key_version, version,"
            " status, created_at, updated_at"
            f" FROM character_private_vault WHERE event_id IN ({marks})",
            event_ids).fetchall()
    return {r["event_id"]: {"exists": True, **dict(r)} for r in rows}


def private_truths_for_guard(character_id: str) -> list[str]:
    """Decrypted private truths for the post-generation guard ONLY
    (app/journal_guard.py). Active and revoked rows both guard —
    revoking an event does not make its secret public. Archived
    rows are retired from guarding. Any failure to read or
    decrypt raises VaultError so the caller can fail closed
    (JournalGuardUnavailable -> ReviewUnavailable, queued retry)
    instead of sending unchecked or breaking the reply pass with
    a raw database error."""
    try:
        with _connect() as conn:
            if not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                    " AND name = 'character_private_vault'").fetchone():
                # Fail closed (ChatGPT review P1): a missing vault
                # table means the guard cannot know the private
                # truths — returning [] would silently pass every
                # reply unchecked. init_db() creates the table, so
                # absence is a broken/restored-partial database.
                raise VaultError(
                    "private vault table missing; guard fails closed")
            rows = conn.execute(
                "SELECT private_truth_enc FROM character_private_vault"
                " WHERE character_id = ?"
                " AND status IN ('active','revoked')",
                (character_id,)).fetchall()
    except VaultError:
        raise
    except (sqlite3.Error, OSError) as e:
        # Connection/query failure (locked, unreadable, corrupt):
        # the guard cannot confirm the private truths, so this is
        # the same fail-closed case as a missing table — never an
        # empty list, never a raw sqlite error escaping the
        # ReviewUnavailable retry path.
        raise VaultError(
            "private vault cannot be read; guard fails closed"
        ) from e
    texts = []
    for row in rows:
        try:
            texts.append(decrypt_private_truth(row[0]))
        except (InvalidToken, ValueError, OSError) as e:
            raise VaultError(
                "vault row cannot be decrypted; guard fails closed"
            ) from e
    return texts
