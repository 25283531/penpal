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
deleted letters, memories and persona summaries, and the Batch 2
memory child tables (memory_usage / memory_sources / correction_log
/ memory_control_events / memory_anchor / memory_revisions /
memory_subjects) in composite-FK order.

Backup anti-resurrection: deletion goes through the Batch 2
tombstone protocol (target_type="account") — the independent
fault domain durably records a minimal marker (opaque device_id +
timestamp, no email, no content) and publishes the commit manifest
BEFORE the main-DB erase. If the main DB is later restored from a
pre-deletion backup, startup recovery (database.init_db ->
tombstones.recover) replays the account tombstone and erases the
restored account before serving. Success is reported only after
the manifest commit; if the independent domain cannot confirm,
DeletionNotCommitted propagates and the caller must not report
success (the account's tokens are revoked as isolation). The
same isolation applies when the marker has committed but the
main-DB erase itself fails: tokens are revoked immediately, the
error propagates (never success), and a retry or startup
recovery replays the committed marker to finish the erase.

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

from . import database, journal, tombstones

# Batch 2 memory child tables, in composite-FK dependency order:
# usage/sources/correction/control/anchor reference memories,
# revisions and letters; revisions reference memories and subjects;
# memories.current_revision_id references revisions (circular FK,
# broken by NULLing the pointer before deleting revisions).
_MEMORY_CHILD_TABLES = (
    "memory_embeddings",
    "memory_anchor_events",
    "memory_usage",
    "memory_sources",
    "correction_log",
    "memory_control_events",
    "memory_anchor",
)

# Tables keyed directly by device_id, after the memory children and
# revisions/subjects above: memories before letters is not required
# (no FK between them once sources/usage are gone).
_DEVICE_TABLES = (
    "memories",
    "letters",
    "interaction_events",
    "enclosed_photos",
    "persona_summary_versions",
    "persona",
    "memory_settings",
    "consolidation_runs",
    "consolidation_pending",
    "consolidation_applied",
    "relationships",
    "point_events",
    "unlocks",
    "subscriptions",
    "entitlement_state",
    "invite_codes",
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



def _hard_delete_account(device_id: str, email: str) -> dict[str, int]:
    """One-transaction hard delete (the tombstone erase step).

    Raises LookupError when the account row no longer matches —
    checked inside the write transaction. Any other failure rolls
    the whole transaction back.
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
            # Batch 3 review retry state (counts/codes only, keyed
            # by letter id): erase with the letters it references.
            if _table_exists(conn, "review_attempts") and letter_ids:
                marks = ",".join("?" * len(letter_ids))
                cur = conn.execute(
                    f"DELETE FROM review_attempts WHERE letter_id IN ({marks})",
                    letter_ids)
                counts["review_attempts"] = cur.rowcount
            if _table_exists(conn, "crisis_intent_verdicts") \
                    and letter_ids:
                marks = ",".join("?" * len(letter_ids))
                cur = conn.execute(
                    "DELETE FROM crisis_intent_verdicts"
                    f" WHERE letter_id IN ({marks})", letter_ids)
                counts["crisis_intent_verdicts"] = cur.rowcount
            for table in _MEMORY_CHILD_TABLES:
                if _table_exists(conn, table):
                    cur = conn.execute(
                        f"DELETE FROM {table} WHERE device_id = ?",
                        (device_id,),
                    )
                    counts[table] = cur.rowcount
            if _table_exists(conn, "memory_revisions"):
                # Break the circular FK before deleting revisions.
                conn.execute(
                    "UPDATE memories SET current_revision_id = NULL"
                    " WHERE device_id = ?", (device_id,))
                cur = conn.execute(
                    "DELETE FROM memory_revisions WHERE device_id = ?",
                    (device_id,))
                counts["memory_revisions"] = cur.rowcount
            if _table_exists(conn, "memory_subjects"):
                cur = conn.execute(
                    "DELETE FROM memory_subjects WHERE device_id = ?",
                    (device_id,))
                counts["memory_subjects"] = cur.rowcount
            # Batch 6 journal per-device rows: disclosure, usage,
            # and private guards bound to this owner die with the
            # account. Character-global public journal / base state
            # / global behavior and the Private Vault are character
            # data, not user data, and stay. Tombstone replay of
            # this erase keeps a backup restore from resurrecting
            # the deleted disclosure/usage rows.
            counts.update(journal.delete_device_journal_data(
                conn, device_id))
            # Wallet 1B: personal usage rows die with the account;
            # identifier-free site daily is not decremented.
            from . import usage_ledger as _usage_ledger
            counts.update(_usage_ledger.delete_principal_in_txn(
                conn, device_id))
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


def erase_account_record(record: dict) -> dict[str, int]:
    """Tombstone erase callback for target_type="account":
    idempotent — an already-erased account (normal replay) is a
    no-op; a restored-from-backup account is erased again. The
    email is read from the restored user row, never stored in the
    tombstone marker."""
    if record.get("target_type") != "account":
        return {}
    device_id = record.get("device_id")
    if not device_id:
        return {}
    user = database.get_user_by_device(device_id)
    if user is None:
        return {}
    # A device_id is freshly random per registration, but never
    # let an old marker erase an account created after the
    # deletion (only a restored pre-deletion account may match).
    created = user.get("created_at") or ""
    deleted_at = record.get("deleted_at") or ""
    if created and deleted_at and created > deleted_at:
        return {}
    return _hard_delete_account(device_id, user["email"])


def isolate_account_record(record: dict) -> None:
    """Pending (uncommitted) account deletion: revoke all tokens
    so the account cannot keep being used in-app while the
    deletion intent is outstanding. Success is never reported."""
    if record.get("target_type") != "account":
        return
    device_id = record.get("device_id")
    if not device_id:
        return
    with database.connect() as conn:
        conn.execute(
            "UPDATE devices SET token_version = token_version + 1"
            " WHERE device_id = ?", (device_id,))


def delete_account(device_id: str, email: str) -> dict[str, int]:
    """Delete the account bound to (device_id, email) through the
    tombstone protocol: independent-domain marker + manifest
    commit first, then the one-transaction hard delete, so a
    later backup restore cannot resurrect the account (startup
    recovery replays the marker before serving).

    Raises LookupError when the account does not match,
    tombstones.DeletionNotCommitted when the independent domain
    cannot confirm (nothing reported deleted), and propagates
    erase failures (marker committed; a retry settles it).
    Returns per-table deleted-row counts."""
    user = database.get_user_by_device(device_id)
    if user is None or user["email"] != email:
        raise LookupError("account not found")
    captured: dict[str, int] = {}

    def _erase(record: dict) -> None:
        # delete_target settles ALL prior intents through this
        # callback: memory/letter records go to their own erase.
        if record.get("target_type") != "account":
            database._erase_tombstone_target(record)
            return
        counts = erase_account_record(record)
        if record.get("device_id") == device_id and counts:
            captured.update(counts)

    tombstones.delete_target(
        target_type="account", target_id=0, device_id=device_id,
        character_id=None, erase=_erase,
        # Dispatching isolate: settling a prior memory/letter
        # intent (or its committed erase failing) quarantines
        # that target too, not just this account.
        isolate=database._isolate_tombstone_target)
    if not captured:
        # Erased while settling a prior pending intent for this
        # same account, or already gone: verify, don't fake counts.
        if database.get_user_by_device(device_id) is not None:
            raise LookupError("account not found")
    return captured
