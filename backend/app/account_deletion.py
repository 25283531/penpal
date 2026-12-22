"""Real account deletion (Play batch B): hard-delete one account.

Google Play requires apps that allow account creation to offer both
an in-app deletion path and a web deletion resource, and the privacy
policy's deletion wording must match what the code actually does.
This module is that implementation: one BEGIN IMMEDIATE transaction
that removes the user row, the bound device row, and every row keyed
by that device_id / email — letters, AI replies, memories, persona
summaries, relationships, points, unlocks, enclosed-photo records,
consolidation state and applied-ledger rows, subscriptions,
verification codes, send/login logs, referrals and merge records —
plus the crisis-eligibility / lineage records that reference the
deleted letters, memories and persona summaries.

Deliberately NOT deleted (disclosed in the privacy policy):
- admin_audit_log rows: append-only, contain only time / operator /
  letter id / reason, never letter content or the user's email.
- violation_stats / scheduler_runs: aggregate counters only, no
  device id, no email, no text.

The transaction is all-or-nothing: any failure rolls everything
back and the account stays fully usable. Callers verify identity
(password or emailed code) BEFORE calling; this module only deletes.

Known narrow race (documented in the PR): a consolidation run that
already read the user's letters and is waiting on an LLM call when
deletion commits publishes through the eligibility version snapshot,
which no longer matches (the records are gone), so distilled
memories / LLM persona summaries cannot be written back. Reply
generation is likewise claim-gated on the letter row still existing.
Only rule-based fallback bookkeeping (an empty persona shell /
last-run timestamp, no user content) could theoretically reappear
under the deleted device_id; it carries no letter or memory text
and is unreachable because the device and user rows are gone.
"""
import sqlite3

from . import database

# Tables keyed directly by device_id. Order does not matter (no FKs),
# but content tables go first so a failure mid-way leaves the account
# row in place for a retry after rollback anyway.
_DEVICE_TABLES = (
    "letters",
    "enclosed_photos",
    "memories",
    "persona",
    "memory_settings",
    "consolidation_runs",
    "consolidation_pending",
    "consolidation_applied",
    "relationships",
    "point_events",
    "unlocks",
    "subscriptions",
)

_EMAIL_TABLES = (
    "verification_codes",
    "email_send_events",
    "email_send_failures",
)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _delete_eligibility_records(
    conn: sqlite3.Connection,
    device_id: str,
    letter_ids: list[int],
    memory_ids: list[int],
) -> dict[str, int]:
    """Remove crisis-eligibility + lineage rows referencing the
    deleted content. Those tables are owned by app/eligibility.py
    (Batch 1/2 territory — not modified here); this only deletes
    rows, and tolerates the tables being absent on an old DB."""
    counts: dict[str, int] = {}
    if not _table_exists(conn, "content_eligibility"):
        return counts
    # Persona summaries are identified as "device_id:character_id".
    persona_prefix = f"{device_id}:"
    targets: list[tuple[str, str]] = (
        [(str(i), "letter") for i in letter_ids]
        + [(str(i), "memory") for i in memory_ids]
    )
    deleted = 0
    for source_id, source_type in targets:
        cur = conn.execute(
            "DELETE FROM content_eligibility"
            " WHERE source_id = ? AND source_type = ?",
            (source_id, source_type),
        )
        deleted += cur.rowcount
    cur = conn.execute(
        "DELETE FROM content_eligibility WHERE source_type ="
        " 'persona_summary' AND substr(source_id, 1, ?) = ?",
        (len(persona_prefix), persona_prefix),
    )
    deleted += cur.rowcount
    counts["content_eligibility"] = deleted

    if _table_exists(conn, "content_lineage"):
        deleted = 0
        for source_id, source_type in targets:
            cur = conn.execute(
                "DELETE FROM content_lineage WHERE"
                " (source_id = ? AND source_type = ?)"
                " OR (derived_id = ? AND derived_type = ?)",
                (source_id, source_type, source_id, source_type),
            )
            deleted += cur.rowcount
        cur = conn.execute(
            "DELETE FROM content_lineage WHERE"
            " (source_type = 'persona_summary'"
            "  AND substr(source_id, 1, ?) = ?)"
            " OR (derived_type = 'persona_summary'"
            "  AND substr(derived_id, 1, ?) = ?)",
            (len(persona_prefix), persona_prefix,
             len(persona_prefix), persona_prefix),
        )
        deleted += cur.rowcount
        counts["content_lineage"] = deleted
    return counts



def delete_account(device_id: str, email: str) -> dict[str, int]:
    """Hard-delete the account bound to (device_id, email).

    Returns per-table deleted-row counts. Raises LookupError when
    the account row no longer matches (already deleted / mismatched
    pair) — checked inside the write transaction so two concurrent
    deletion requests cannot both report success. Any other failure
    rolls the whole transaction back.
    """
    conn = database.connect()
    conn.isolation_level = None  # explicit BEGIN IMMEDIATE below
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            user = conn.execute(
                "SELECT email, device_id FROM users"
                " WHERE email = ? AND device_id = ?",
                (email, device_id),
            ).fetchone()
            if user is None:
                raise LookupError("account not found")
            letter_ids = [
                r[0] for r in conn.execute(
                    "SELECT id FROM letters WHERE device_id = ?",
                    (device_id,),
                ).fetchall()
            ]
            memory_ids = [
                r[0] for r in conn.execute(
                    "SELECT id FROM memories WHERE device_id = ?",
                    (device_id,),
                ).fetchall()
            ]
            counts: dict[str, int] = {}
            counts.update(_delete_eligibility_records(
                conn, device_id, letter_ids, memory_ids))
            for table in _DEVICE_TABLES:
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE device_id = ?",
                    (device_id,),
                )
                counts[table] = cur.rowcount
            for table in _EMAIL_TABLES:
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE email = ?", (email,)
                )
                counts[table] = cur.rowcount
            cur = conn.execute(
                "DELETE FROM login_attempts WHERE account = ?", (email,)
            )
            counts["login_attempts"] = cur.rowcount
            cur = conn.execute(
                "DELETE FROM referrals WHERE inviter_device_id = ?"
                " OR referred_device_id = ?",
                (device_id, device_id),
            )
            counts["referrals"] = cur.rowcount
            cur = conn.execute(
                "DELETE FROM device_merges WHERE source_device_id = ?"
                " OR target_device_id = ?",
                (device_id, device_id),
            )
            counts["device_merges"] = cur.rowcount
            cur = conn.execute(
                "DELETE FROM users WHERE email = ?", (email,)
            )
            counts["users"] = cur.rowcount
            cur = conn.execute(
                "DELETE FROM devices WHERE device_id = ?", (device_id,)
            )
            counts["devices"] = cur.rowcount
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return counts
    finally:
        conn.close()
