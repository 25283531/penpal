"""SQLite storage for Penpal (stdlib sqlite3, no ORM).

Forked from future-me's storage design, rewritten for penpal — there
are NO wishes / check-ins / daily sentences / TTS tables here. Every
memory, persona and letter is scoped to one (device_id, character_id)
pair, so character A can never recall character B's letters.

Tables:
- devices: device_id + age (NULL for anonymous read-only devices
  with no known age) + minor_mode + plan (free/member/premium; a
  CACHE of the subscription-derived tier, synced only by
  app/billing.py after store verification — never trusted on its
  own, see billing.current_tier) + emergency_contact (encrypted) +
  birth_date (encrypted, 18+ gate for new registrations; NULL for
  anonymous / legacy rows).
- subscriptions: store-verified subscriptions (Google Play / App
  Store), one row per purchase. The purchase token is stored only
  as a SHA256 hash. This table — not devices.plan — drives
  entitlement.
- users: email accounts; birth_date likewise encrypted, NULL for
  legacy accounts (old accounts are never re-gated).
- characters: seeded overseas 21 from app/characters.py (fixed text)
  plus admin-created rows (listing_status draft/ready/retired).
- issues / issue_characters: monthly pen-pal issue (统一刊物). Contacts
  (letters), access (subscription tier) and tickets (unlocks) stay
  separate; an issue only adds discovery/write access for its window.
- relationships: one row per (device, character); status active/ended;
  ended_at + reconnect_until (+30 days). Ended rows stay user-visible
  for 30 days, then user-invisible; letters/memories stay encrypted
  until the account itself is deleted (app/account_deletion.py hard-
  deletes everything — Play batch B).
- letters: user letters (direction=user, status in_transit/replied)
  and AI replies (direction=ai, status delivered, ai_generated=1).
  Text is Fernet-encrypted at rest.
- memories / persona / consolidation_runs: per (device, character),
  relevance-selected injection, cited-only importance gain,
  fading, daily consolidation, at most one insight per run;
  user-manageable via the memory API (view/edit/delete/stop).
- point_events / unlocks / referrals: points (+1 write / +1 read /
  +1 login once a day) and unlock counters.
- settings / admin_sessions / admin_messages / admin_activities:
  admin console config and fetch-on-open content.
- violation_stats: TYPE + COUNT per day only. Never text, never device.
"""
import difflib
import hashlib
import json
import logging
import re
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .characters import (
    BY_ID, CHARACTERS, EN_FIELDS, UNLOCK_ORDER, enclosed_photo_catalog,
    placeholder_photos,
)
from .consolidation_schema import (
    CONFIDENCES, ENTITIES, FACT_KEYS, MEMORY_KINDS, MEMORY_STATUSES,
    MULTI_VALUE_FACT_KEYS, SINGLE_VALUE_FACT_KEYS, UPDATE_REASONS,
)
from .lang import EN as LANG_EN, detect_language
from .config import settings
from .crypto import (decrypt_or_keep, decrypt_text,
                     encrypt_text, hmac_digest, is_encrypted)

logger = logging.getLogger(__name__)

CHARACTERS_TABLE_SQL = """CREATE TABLE characters (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    age INTEGER,
    gender TEXT NOT NULL,
    occupation TEXT NOT NULL,
    appearance TEXT NOT NULL,
    personality TEXT NOT NULL,
    hobbies TEXT NOT NULL,
    writing_style TEXT NOT NULL,
    interaction_personality TEXT,
    work_content TEXT,
    visual_color TEXT,
    region_weights TEXT,
    is_ai_persona INTEGER NOT NULL DEFAULT 0,
    topics TEXT NOT NULL,
    boundaries TEXT NOT NULL,
    life_history TEXT NOT NULL,
    photo_prompt TEXT NOT NULL,
    photo_url TEXT,
    photo_status TEXT NOT NULL DEFAULT 'pending',
    city TEXT,
    motto TEXT,
    photos TEXT,
    candid_photos TEXT,
    relationship TEXT NOT NULL DEFAULT '知己',
    unlocked_by_default INTEGER NOT NULL DEFAULT 1,
    listing_status TEXT NOT NULL DEFAULT 'ready',
    name_en TEXT,
    occupation_en TEXT,
    city_en TEXT,
    motto_en TEXT,
    personality_en TEXT,
    writing_style_en TEXT,
    boundaries_en TEXT,
    life_history_en TEXT
)"""

# ---- Batch 2 (B+J) memory schema: immutable revisions (定稿 §2.1) ----
# Field ownership: memories is the identity/control row (disabled
# cache, recall/fading operational state, current_revision_id
# pointer); every fact field lives on memory_revisions and a
# committed revision is NEVER updated — changes append a new
# revision and CAS-move the pointer in the same transaction.
# kind/text/emotion/importance columns on memories are a synced
# cache of the current revision for legacy readers (decrypt_export,
# raw-row backfill); current-state queries read through the
# revision. importance additionally carries operational ranking
# state (recall bump / fading decay) that is not a fact change and
# therefore does not mint revisions; the revision's importance is
# the snapshot at fact-change time.
# Circular FK memories.current_revision_id <-> revisions.memory_id
# is resolved by insert order inside one transaction (memories row
# with NULL pointer -> first revision -> backfill pointer), NOT by
# DEFERRABLE constraints (定稿二选一写死). NULL pointer outside a
# transaction only occurs for legacy raw-inserted rows, which are
# backfilled on migration / first write and read via LEFT JOIN
# COALESCE until then.

def _letters_table_sql(name: str = "letters") -> str:
    return f"""CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL,
    reply_due_at TEXT,
    is_first INTEGER NOT NULL DEFAULT 0,
    is_account_first INTEGER NOT NULL DEFAULT 0,
    ai_generated INTEGER NOT NULL DEFAULT 0,
    read_at TEXT,
    user_read_at TEXT,
    character_read_at TEXT,
    enclosed_photo TEXT,
    sender_place TEXT,
    sender_country TEXT,
    recipient_place TEXT,
    recipient_country TEXT,
    cadence_state_snapshot TEXT,
    cadence_gap_days_snapshot INTEGER,
    -- Prelaunch A2: 1 only for user letters created through the
    -- atomic API send path; the one-in-transit partial unique index
    -- is scoped to these rows (see _ensure_one_in_transit_index).
    one_outstanding_guard INTEGER NOT NULL DEFAULT 0,
    expedited_at TEXT,
    processing_lease_until TEXT,
    processing_lease_token TEXT,
    -- De-AI 1B: generation metadata JSON (prompt_version /
    -- character_id / letter_round / relationship_stage /
    -- structure_variant / character_style_version ...). Nullable:
    -- legacy rows and user letters read NULL. Deliberately NOT in
    -- LETTER_COLUMNS — internal traceability only, never API output.
    generation_metadata TEXT,
    created_at TEXT NOT NULL,
    replied_at TEXT,
    UNIQUE (id, device_id, character_id)
)"""


def _memories_table_sql(name: str = "memories") -> str:
    return f"""CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    importance REAL NOT NULL DEFAULT 0.5,
    emotion TEXT,
    recall_count INTEGER NOT NULL DEFAULT 0,
    last_recalled_at TEXT,
    faded INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    current_revision_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (id, device_id, character_id),
    FOREIGN KEY (current_revision_id, id)
        REFERENCES memory_revisions (revision_id, memory_id)
)"""


MEMORY_BATCH2_DDL = """
CREATE TABLE IF NOT EXISTS memory_subjects (
    subject_id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    subject_label TEXT NOT NULL,
    subject_label_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    deleted_at TEXT,
    UNIQUE (subject_id, device_id, character_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_subjects_label
    ON memory_subjects (device_id, character_id, subject_label_hash)
    WHERE deleted_at IS NULL;
CREATE TABLE IF NOT EXISTS memory_revisions (
    revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    revision_no INTEGER NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    entity TEXT NOT NULL DEFAULT 'user',
    fact_key TEXT NOT NULL DEFAULT 'other',
    subject_id INTEGER,
    valid_from TEXT,
    valid_to TEXT,
    valid_until TEXT,
    event_time TEXT,
    time_precision TEXT,
    confidence TEXT NOT NULL DEFAULT 'medium',
    importance REAL NOT NULL DEFAULT 0.5,
    emotion TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by INTEGER,
    update_reason TEXT,
    recorded_at TEXT NOT NULL,
    system_from TEXT NOT NULL,
    change_reason TEXT NOT NULL DEFAULT 'create',
    source_run_id TEXT,
    migration_batch_id TEXT,
    UNIQUE (memory_id, revision_no),
    UNIQUE (revision_id, memory_id),
    UNIQUE (revision_id, memory_id, device_id, character_id),
    FOREIGN KEY (memory_id, device_id, character_id)
        REFERENCES memories (id, device_id, character_id),
    FOREIGN KEY (subject_id, device_id, character_id)
        REFERENCES memory_subjects (subject_id, device_id, character_id)
);
CREATE INDEX IF NOT EXISTS idx_memory_revisions_slot
    ON memory_revisions (device_id, character_id, entity, fact_key, status);
CREATE TABLE IF NOT EXISTS memory_sources (
    source_id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL,
    revision_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    source_letter_id INTEGER NOT NULL,
    evidence_type TEXT NOT NULL DEFAULT 'direct',
    evidence_span TEXT,
    recorded_at TEXT NOT NULL,
    UNIQUE (revision_id, source_letter_id, evidence_type),
    FOREIGN KEY (revision_id, memory_id, device_id, character_id)
        REFERENCES memory_revisions
            (revision_id, memory_id, device_id, character_id),
    FOREIGN KEY (source_letter_id, device_id, character_id)
        REFERENCES letters (id, device_id, character_id)
);
CREATE INDEX IF NOT EXISTS idx_memory_sources_letter
    ON memory_sources (source_letter_id);
CREATE TABLE IF NOT EXISTS memory_control_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('disable', 'enable')),
    recorded_at TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'user',
    reason TEXT,
    previous_state INTEGER,
    new_state INTEGER,
    FOREIGN KEY (memory_id, device_id, character_id)
        REFERENCES memories (id, device_id, character_id)
);
CREATE TABLE IF NOT EXISTS memory_anchor (
    memory_id INTEGER PRIMARY KEY,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    anchor INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    reason TEXT,
    FOREIGN KEY (memory_id, device_id, character_id)
        REFERENCES memories (id, device_id, character_id)
);
"""
# correction_log before memory_usage: usage references it.
# Every reference carries the tenant columns (composite FK), so a
# usage/correction row can never bind another tenant's letter,
# memory, revision or correction (dual-review: memory_usage /
# correction_log composite FKs). attempted_target_memory_id has
# deliberately NO foreign key: it audits a proposal aimed at a
# missing/foreign memory, which target_memory_id (FK-checked,
# NULL in that case) cannot represent.
MEMORY_BATCH2_DDL += """
CREATE TABLE IF NOT EXISTS correction_log (
    correction_id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    target_memory_id INTEGER,
    attempted_target_memory_id INTEGER,
    new_revision_id INTEGER,
    trigger_letter_ids TEXT NOT NULL DEFAULT '[]',
    correction_type TEXT,
    result TEXT NOT NULL,
    user_confirmed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (correction_id, device_id, character_id),
    CHECK (new_revision_id IS NULL OR target_memory_id IS NOT NULL),
    FOREIGN KEY (target_memory_id, device_id, character_id)
        REFERENCES memories (id, device_id, character_id),
    FOREIGN KEY (new_revision_id, target_memory_id,
                 device_id, character_id)
        REFERENCES memory_revisions
            (revision_id, memory_id, device_id, character_id)
);
CREATE TABLE IF NOT EXISTS memory_usage (
    usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    letter_id INTEGER,
    memory_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    revision_id INTEGER,
    injected_at TEXT NOT NULL,
    injection_rank INTEGER,
    confidence_at_use TEXT,
    status_at_use TEXT,
    claimed_usage INTEGER,
    usage_validation TEXT,
    user_corrected INTEGER NOT NULL DEFAULT 0,
    correction_id INTEGER,
    FOREIGN KEY (memory_id, device_id, character_id)
        REFERENCES memories (id, device_id, character_id),
    FOREIGN KEY (letter_id, device_id, character_id)
        REFERENCES letters (id, device_id, character_id),
    FOREIGN KEY (revision_id, memory_id, device_id, character_id)
        REFERENCES memory_revisions
            (revision_id, memory_id, device_id, character_id),
    FOREIGN KEY (correction_id, device_id, character_id)
        REFERENCES correction_log
            (correction_id, device_id, character_id)
);
CREATE TABLE IF NOT EXISTS memory_embeddings (
    revision_id INTEGER PRIMARY KEY,
    memory_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    embedding BLOB,
    embedding_provider TEXT,
    embedding_model TEXT,
    embedding_version TEXT,
    embedding_dimension INTEGER,
    embedding_created_at TEXT,
    embedding_eligible INTEGER NOT NULL DEFAULT 1,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    next_retry_at TEXT,
    FOREIGN KEY (revision_id, memory_id, device_id, character_id)
        REFERENCES memory_revisions
            (revision_id, memory_id, device_id, character_id)
);
CREATE INDEX IF NOT EXISTS idx_memory_embeddings_tenant
    ON memory_embeddings (device_id, character_id);
CREATE TABLE IF NOT EXISTS memory_anchor_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    anchor INTEGER NOT NULL,
    reason TEXT,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (memory_id, device_id, character_id)
        REFERENCES memories (id, device_id, character_id)
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    age INTEGER,
    minor_mode INTEGER NOT NULL DEFAULT 0,
    plan TEXT NOT NULL DEFAULT 'free',
    emergency_contact TEXT,
    birth_date TEXT,
    -- H1: token version embedded in every issued token; bumping it
    -- revokes all previously issued tokens for the device (logout /
    -- password change / reset). 0 = pre-versioning rows.
    token_version INTEGER NOT NULL DEFAULT 0,
    -- P2 postmark region: country (ISO alpha-2) + province/state only,
    -- never a precise city. region_source: 'system' (locale report,
    -- fills only while unset) or 'user' (account setting, wins).
    region_country TEXT,
    region_state TEXT,
    region_source TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS characters (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    age INTEGER,
    gender TEXT NOT NULL,
    occupation TEXT NOT NULL,
    appearance TEXT NOT NULL,
    personality TEXT NOT NULL,
    hobbies TEXT NOT NULL,
    writing_style TEXT NOT NULL,
    interaction_personality TEXT,
    work_content TEXT,
    visual_color TEXT,
    region_weights TEXT,
    is_ai_persona INTEGER NOT NULL DEFAULT 0,
    topics TEXT NOT NULL,
    boundaries TEXT NOT NULL,
    life_history TEXT NOT NULL,
    photo_prompt TEXT NOT NULL,
    photo_url TEXT,
    photo_status TEXT NOT NULL DEFAULT 'pending',
    city TEXT,
    motto TEXT,
    photos TEXT,
    candid_photos TEXT,
    relationship TEXT NOT NULL DEFAULT '知己',
    unlocked_by_default INTEGER NOT NULL DEFAULT 1,
    listing_status TEXT NOT NULL DEFAULT 'ready',
    name_en TEXT,
    occupation_en TEXT,
    city_en TEXT,
    motto_en TEXT,
    personality_en TEXT,
    writing_style_en TEXT,
    boundaries_en TEXT,
    life_history_en TEXT
);
CREATE TABLE IF NOT EXISTS relationships (
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    ended_at TEXT,
    reconnect_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (device_id, character_id)
);
__LETTERS_DDL__;
-- P2: photos already sent to a user, one row per (device, character,
-- photo) — the no-repeat record for enclosed photos. letter_id is the
-- reply the photo travelled with.
CREATE TABLE IF NOT EXISTS enclosed_photos (
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    photo_id TEXT NOT NULL,
    letter_id INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (device_id, character_id, photo_id)
);
__MEMORIES_DDL__;
-- Transactional outbox for persona advancement (PR35 review P1):
-- claim_and_create_reply inserts one pending event per completed
-- non-crisis exchange in the SAME transaction as the reply; the
-- processor advances persona + marks the event done in ONE
-- transaction, so a crash anywhere leaves it pending for retry
-- and can never double-count. letter_id is the idempotency key.
CREATE TABLE IF NOT EXISTS interaction_events (
    letter_id INTEGER PRIMARY KEY,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    arrival_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_interaction_events_pending
    ON interaction_events (status, letter_id);
CREATE TABLE IF NOT EXISTS persona (
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    relationship_stage TEXT NOT NULL DEFAULT '初识',
    summary TEXT NOT NULL DEFAULT '',
    -- 'llm' | 'rule' | '': a rule-based fallback summary must never
    -- overwrite an LLM-written one (persona drift guard).
    summary_source TEXT NOT NULL DEFAULT '',
    traits TEXT NOT NULL DEFAULT '{"warmth": 0.5}',
    interaction_count INTEGER NOT NULL DEFAULT 0,
    -- Batch 5 (定稿 §6/§7): depth is a high-water mark (never
    -- declines with time), familiarity decays after long silence
    -- to a stage floor, cadence is the contact rhythm dimension
    -- (active/quiet/dormant) — separate from the stage, which
    -- never downgrades on silence.
    relationship_depth INTEGER NOT NULL DEFAULT 0,
    interaction_familiarity REAL NOT NULL DEFAULT 0.2,
    cadence_state TEXT NOT NULL DEFAULT 'active',
    cadence_gap_days INTEGER,
    last_interaction_at TEXT,
    summary_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (device_id, character_id)
);
-- Batch 5 (定稿 §6): every persona_summary change archives a
-- version (encrypted body + encrypted unified diff + the lineage
-- source snapshot it derived from) so a summary can be rolled
-- back — rollback re-checks that snapshot's eligibility first,
-- so a deleted/invalidated source cannot be resurrected.
CREATE TABLE IF NOT EXISTS persona_summary_versions (
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    summary TEXT NOT NULL,
    summary_source TEXT NOT NULL DEFAULT '',
    diff TEXT NOT NULL DEFAULT '',
    sources_json TEXT NOT NULL DEFAULT '[]',
    change_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (device_id, character_id, version_no)
);
CREATE TABLE IF NOT EXISTS memory_settings (
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    -- User switch: all memories for this character are stopped
    -- (not injected, no new distillation) until re-enabled.
    disabled_all INTEGER NOT NULL DEFAULT 0,
    embedding_enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (device_id, character_id)
);
CREATE TABLE IF NOT EXISTS consolidation_runs (
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    last_run_at TEXT NOT NULL,
    PRIMARY KEY (device_id, character_id)
);
-- Batch 1 / L structured output (定稿 §3.2): a consolidation job
-- whose LLM output failed strict schema validation twice (initial +
-- one correction retry) lands here instead of producing pseudo
-- memories or a persona update. One row per idempotency key;
-- re-runs of the same job bump attempts on the same row. Only the
-- SHA-256 of the raw output is stored, never the output itself.
CREATE TABLE IF NOT EXISTS consolidation_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    source_letter_ids TEXT NOT NULL,
    extractor_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    result_hash TEXT NOT NULL,
    validated_result_enc TEXT,
    error_reason TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- Idempotency ledger for successfully applied consolidation jobs:
-- a replay with the same key is recognised before any LLM call and
-- never writes memories/persona twice.
CREATE TABLE IF NOT EXISTS consolidation_applied (
    idempotency_key TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    source_letter_ids TEXT NOT NULL,
    extractor_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    result_hash TEXT NOT NULL,
    memories_added INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS point_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    points INTEGER NOT NULL,
    ref_id TEXT,
    date TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS unlocks (
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (device_id, character_id)
);
-- Monthly issue (月度征友启事): one unified roster for everyone.
-- status: draft (admin only) / published (phase derived from the
-- server clock: future / current / grace / archive). grace_until is
-- always ends_at + 7 days, computed server-side, never client-set.
CREATE TABLE IF NOT EXISTS issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    grace_until TEXT NOT NULL,
    is_inaugural INTEGER NOT NULL DEFAULT 0,
    published_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS issue_characters (
    issue_id INTEGER NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    character_id TEXT NOT NULL,  -- no FK: roster history must
    -- survive character-row surgery, like letters/unlocks
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_new INTEGER NOT NULL DEFAULT 0,
    is_carryover INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (issue_id, character_id)
);
CREATE INDEX IF NOT EXISTS idx_issue_characters_character
    ON issue_characters (character_id);
CREATE TABLE IF NOT EXISTS entitlement_state (
    device_id TEXT PRIMARY KEY,
    archive_tickets INTEGER NOT NULL DEFAULT 0,
    ticket_anchor_at TEXT,
    ticket_anchor_last_seen_at TEXT,
    expedite_month TEXT,
    expedite_used INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS referrals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inviter_device_id TEXT NOT NULL,
    referred_device_id TEXT NOT NULL UNIQUE,
    successful INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
-- Shareable invite code per account. The code only attributes a
-- referral (no auth power), so it is stored readable for re-display
-- and sharing; rotate_invite_code revokes the old one.
CREATE TABLE IF NOT EXISTS invite_codes (
    device_id TEXT PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_sessions (
    token TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_messages (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    audience TEXT NOT NULL DEFAULT 'all',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_activities (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    image_url TEXT,
    start_at TEXT,
    end_at TEXT,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS violation_stats (
    date TEXT NOT NULL,
    type TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, type)
);
-- Batch 3 (定稿 §5.1): semantic-review retry state per user letter.
-- Counts/codes only, never letter or draft text. A letter whose
-- reply cannot be semantically reviewed stays in_transit (queued);
-- attempts accumulate across scheduler passes, exhaustion alerts
-- once (aggregate counter), and the row is cleared in the same
-- transaction that claims the letter for its reviewed reply — the
-- claim itself (status='in_transit' conditional update) is the
-- anti-duplicate-send state machine.
CREATE TABLE IF NOT EXISTS review_attempts (
    letter_id INTEGER PRIMARY KEY,
    attempts INTEGER NOT NULL DEFAULT 0,
    alerted INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    next_retry_at TEXT,
    updated_at TEXT NOT NULL
);
-- Crisis-intent dual adjudication verdict per user letter
-- (app/crisis_intent.py). Verdict + judge provider/model ids +
-- rounds only — never letter text, never judge reasons.
CREATE TABLE IF NOT EXISTS crisis_intent_verdicts (
    letter_id INTEGER PRIMARY KEY,
    verdict TEXT NOT NULL CHECK (verdict IN ('crisis', 'harmless')),
    provider1 TEXT NOT NULL DEFAULT '',
    model1 TEXT NOT NULL DEFAULT '',
    provider2 TEXT NOT NULL DEFAULT '',
    model2 TEXT NOT NULL DEFAULT '',
    rounds INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
-- M1: email accounts (one device_id bound per user, created at registration)
CREATE TABLE IF NOT EXISTS users (
    email TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    email_verified INTEGER NOT NULL DEFAULT 0,
    verified_at TEXT,
    age INTEGER,
    birth_date TEXT,
    device_id TEXT UNIQUE NOT NULL,
    display_name TEXT,
    region_country TEXT,
    region_state TEXT,
    created_at TEXT NOT NULL
);
-- M1: email verification / reset codes (SHA256 of the code only, never the code)
CREATE TABLE IF NOT EXISTS verification_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    purpose TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    used INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
-- M1: one-time image captchas (SHA256 of the code, 5-min expiry, single use)
CREATE TABLE IF NOT EXISTS captchas (
    token TEXT PRIMARY KEY,
    code_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
-- Anonymous -> email account merges (one row per merge; the move itself
-- is the idempotency guarantee — moved rows no longer live under the
-- source device, so a repeated merge finds nothing left to move).
CREATE TABLE IF NOT EXISTS device_merges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_device_id TEXT NOT NULL,
    target_device_id TEXT NOT NULL,
    letters_moved INTEGER NOT NULL DEFAULT 0,
    points_moved INTEGER NOT NULL DEFAULT 0,
    points_dropped_duplicate INTEGER NOT NULL DEFAULT 0,
    relationships_moved INTEGER NOT NULL DEFAULT 0,
    memories_moved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
-- M1: send-code events (rate limits) and failures (captcha gating)
CREATE TABLE IF NOT EXISTS email_send_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    ip TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS email_send_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    ip TEXT NOT NULL,
    created_at TEXT NOT NULL
);
-- H2: login-failure log for brute-force lockout (admin + email
-- login). Rows are keyed by kind ("admin" / "email"), client IP and
-- account ("" for admin, normalized email for email login). Only
-- counts + timestamps are stored — never a password.
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ip TEXT NOT NULL,
    account TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
-- Reply scheduler runs (Bug 1 fix): one row per automatic pass, counts
-- only — no device ids, no letter text, no letter ids. The admin
-- dashboard reads these aggregates; a failed letter stays in_transit
-- and is retried by the next pass, never silently dropped.
-- Admin audit log (append-only): every audited view of a letter's
-- decrypted content writes one row here (time, operator, action,
-- letter id, reason, result). The log NEVER contains letter content,
-- and there is intentionally NO delete function or delete endpoint
-- for this table.
CREATE TABLE IF NOT EXISTS admin_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    operator TEXT NOT NULL,
    action TEXT NOT NULL,
    letter_id INTEGER,
    reason TEXT NOT NULL,
    note TEXT,
    result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scheduler_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    day TEXT NOT NULL,
    devices INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    replied INTEGER NOT NULL DEFAULT 0,
    queued INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    llm_unavailable INTEGER NOT NULL DEFAULT 0,
    error_counts TEXT NOT NULL DEFAULT '{}',
    error TEXT
);
-- Store billing (Google Play / App Store): one row per verified
-- subscription purchase. purchase_token_hash is SHA256 of the Google
-- purchase token (the token itself is never stored); Apple rows key
-- on original_transaction_id instead. status is one of
-- active/canceled/expired/grace/on_hold/refunded. Entitlement is
-- derived from this table by app/billing.py.
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    product_id TEXT NOT NULL,
    tier TEXT NOT NULL,
    purchase_token_hash TEXT,
    original_transaction_id TEXT,
    status TEXT NOT NULL,
    expires_at TEXT,
    -- Start of the CURRENT continuous coverage segment for this
    -- row: set on first subscribe, kept across continuous
    -- renewals, reset when the same row resubscribes after a
    -- lapse (same purchase token / original transaction). The
    -- archive-ticket anchor is bounded by it so an unobserved
    -- lapse cannot bank tickets. NULL on pre-column rows means
    -- "segment start unknown, fall back to created_at".
    period_started_at TEXT,
    auto_renew INTEGER NOT NULL DEFAULT 0,
    -- Last applied Apple Server Notification (idempotency/ordering):
    -- redeliveries of the same UUID are dropped and notifications
    -- with an older signedDate than the last applied one are stale.
    last_notification_uuid TEXT,
    last_notification_signed_date INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_subscriptions_token
    ON subscriptions (platform, purchase_token_hash)
    WHERE purchase_token_hash IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_subscriptions_original_txn
    ON subscriptions (platform, original_transaction_id)
    WHERE original_transaction_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_subscriptions_device
    ON subscriptions (device_id);
-- Wallet-defense Batch 1A usage ledger (app/usage_ledger.py):
-- one row per actual provider HTTP attempt, numbers/identifiers
-- only, never text. request_id UNIQUE = one request one row.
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
-- Wallet Batch 1B aggregates/reservations (app/usage_ledger.py).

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

# Resolve Batch 2 DDL tokens (single source: the _*_table_sql
# builders above, shared with the migration rebuild). The Batch 2
# child tables are NOT in SCHEMA: on a pre-Batch-2 database they
# would reference memories/letters shapes without the composite
# uniques (foreign-key mismatch on any parent delete); the
# migration creates them after rebuilding the parent tables.
SCHEMA = (SCHEMA
          .replace("__LETTERS_DDL__",
                   _letters_table_sql().replace(
                       "CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1))
          .replace("__MEMORIES_DDL__",
                   _memories_table_sql().replace(
                       "CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1)))

DEFAULT_SETTINGS: dict[str, str] = {
    "llm.default_provider": "qwen",
    "llm.qwen.model": "qwen-plus",
    "llm.qwen.enabled": "1",
    "llm.hunyuan.model": "hunyuan-turbos-latest",
    "llm.hunyuan.enabled": "1",
    "llm.siliconflow.model": "Qwen/Qwen3-8B",
    "llm.siliconflow.enabled": "1",
    "llm.zhipu.model": "glm-4-flash",
    "llm.zhipu.enabled": "1",
    # DeepInfra default: DeepSeek-V3 (non-thinking, strong zh/en;
    # $0.32 in / $0.89 out per 1M tokens on deepinfra.com model
    # catalog when checked 2026-12-22). No key = not configured,
    # so this default never sends traffic until the admin fills
    # deepinfra.api_key. Cheap review alternative:
    # meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo ($0.02/$0.04).
    "llm.deepinfra.model": "deepseek-ai/DeepSeek-V3",
    "llm.deepinfra.enabled": "1",
    "dashscope.api_key": "",
    "hunyuan.api_key": "",
    "siliconflow.api_key": "",
    "zhipu.api_key": "",
    "deepinfra.api_key": "",
    "smtp.host": "smtp.qiye.aliyun.com",
    "smtp.port": "465",
    "smtp.ssl": "1",
    "smtp.user": "",
    "smtp.from": "",
    "smtp.password": "",
    "memory.evolution_enabled": "1",
    "memory.reflection_enabled": "1",
    "memory.consolidation_interval_days": "1",
    # Batch 5 cadence thresholds (定稿 §7, days of silence):
    # <=quiet active, quiet..dormant quiet, >dormant dormant.
    "memory.cadence_quiet_days": "30",
    "memory.cadence_dormant_days": "90",
    # Batch 3 semantic review (app/semantic_review.py): independent
    # provider/model config. Empty provider = auto (prefer a
    # configured provider different from generation; same-provider
    # degraded mode is counted, never silent). Default ON.
    "review.enabled": "1",
    "review.provider": "",
    "review.model": "",
    "review.timeout_seconds": "10",
    # Batch 4 encrypted embeddings (app/embeddings.py): empty
    # provider = auto (SiliconFlow bge-m3, then Qwen
    # text-embedding-v4). Explicit provider must be embedding-
    # capable + configured, never silently falls back.
    "embedding.enabled": "1",
    "embedding.provider": "",
    "embedding.model": "",
    "embedding.timeout_seconds": "5",
    # Multi-model registry (app/model_registry.py): one provider,
    # many models (chat/embedding/rerank), each with busy/idle
    # (Beijing) enable checkboxes. Empty = legacy per-provider
    # single-model fields above. Role entries empty = legacy
    # resolution for that role.
    "llm.models_json": "",
    "llm.idle_batch_limit": "20",
    "generation.entry": "",
    "review.entry": "",
    "embedding.entry": "",
    "rerank.entry": "",
    # Crisis-intent dual adjudication (app/crisis_intent.py): a
    # sensitive-phrase hit is judged in parallel by two judges on
    # different providers/models; both must say harmless, else the
    # crisis template (fail-closed). Empty judge provider/model =
    # auto-pick two configured providers. Disabling restores
    # keyword-only crisis behaviour, never disables the protocol.
    "crisis.intent_enabled": "1",
    "crisis.intent_timeout_seconds": "5",
    "crisis.judge1.provider": "",
    "crisis.judge1.model": "",
    "crisis.judge2.provider": "",
    "crisis.judge2.model": "",
    "crisis_judge1.entry": "",
    "crisis_judge2.entry": "",
    "admin.password_hash": "",
    # Wallet defense Batch 2 caps (hot-tunable in admin; scheme
    # §3: letter tier lines + per-user daily line, optional and
    # failover calls only — required/crisis never gated).
    "wallet.enabled": "1",
    "wallet.tier_consolidation": "40000",
    "wallet.tier_embedding": "50000",
    "wallet.tier_failover": "60000",
    "wallet.daily_cap": "250000",
    # Wallet Batch 3 site-wide alert lines (alert ONLY, never a
    # fuse: required/crisis/optional gating is unchanged when
    # crossed) + manually maintained provider balances (JSON:
    # {"provider": {"balance": n, "currency": "CNY",
    # "low": n}}; providers expose no balance API we can poll).
    "wallet.site_warn_tokens": "2000000",
    "wallet.site_emergency_tokens": "5000000",
    "wallet.provider_balances_json": "",
    # De-AI batch 1B style rules (app/deai_style.py): default OFF.
    # Even when on, only accounts listed in deai.internal_user_ids
    # (comma-separated device_id and/or bound account email) get
    # the style rules; everyone else keeps the legacy prompt.
    # Rollback = set deai.style_enabled back to "0".
    "deai.style_enabled": "0",
    "deai.internal_user_ids": "",
}

SECRET_SETTINGS = {
    "dashscope.api_key",
    "hunyuan.api_key",
    "siliconflow.api_key",
    "zhipu.api_key",
    "deepinfra.api_key",
    "smtp.password",
}

HIDDEN_SETTINGS = {"admin.password_hash", "auth.jwt_secret"}
SETTING_MASK = "********"


def connect() -> sqlite3.Connection:
    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(settings.DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # Batch 2 (定稿 §2.1): composite foreign keys only protect
    # tenant isolation when every connection enables them — the
    # pragma is per-connection, so it is set here, the single
    # connection factory, never relied on by default.
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
    # Crisis content-eligibility + lineage tables (design §1.1).
    # DDL lives in app/eligibility.py (single source); imported
    # lazily because eligibility imports this module for connect().
    from . import eligibility as _eligibility
    _eligibility.ensure_tables()
    # Batch 6 character journal (定稿 §8): public objects + base
    # state seed, and the physically separate Private Vault.
    # Journal tables reference no user tables, so creation order
    # against the Batch 2 migrations does not matter.
    from . import journal as _journal
    from . import journal_vault as _journal_vault
    _journal.ensure_tables()
    _journal_vault.ensure_tables()
    _migrate_columns()
    # Wallet 1B orphan reservations: a crash between reserve and
    # settle conservatively charges the reserved amount before
    # serving (never released, never left occupying).
    from . import usage_ledger as _usage_ledger
    _usage_ledger.ensure_tables()
    _usage_ledger.reclaim_expired()
    _migrate_persona_summary_versions()
    _migrate_persona_last_interaction()
    _migrate_character_age_nullable()
    _migrate_token_versions()
    # Encryption before the revision migration so first revisions
    # copy ciphertext, never legacy plaintext (定稿 §3.4).
    _migrate_encryption()
    _migrate_memory_revisions()
    _migrate_remove_domestic_characters()
    _seed_characters()
    _seed_inaugural_issue()
    _migrate_enclosed_photos()
    _seed_content()
    # Deletion tombstones (定稿 §2.5): replay committed deletions
    # and settle uncommitted intents BEFORE serving. A hard block
    # (missing/HMAC-failed committed tombstone, mirror ahead of
    # the independent checkpoint, ...) propagates and stops
    # startup — serving with a possibly-resurrected deleted
    # memory is worse than not serving.
    _recover_tombstones()
    # A crash mid-supersede converges before serving: single-
    # value slots end with exactly one active fact (idempotent).
    recover_supersede_state()
    # A source whose eligibility recovered while the process was
    # down (or before this entry point existed) must not leave
    # derived memories deletion_pending forever.
    reevaluate_deletion_pending_memories()
    # Last: drop the legacy one-in-transit unique index. Users may
    # send daily while earlier letters are still in transit/unread;
    # only the per-account daily cap limits sending.
    _drop_one_in_transit_index()


ONE_IN_TRANSIT_INDEX = "idx_letters_one_in_transit_per_character"


def _drop_one_in_transit_index() -> bool:
    """Remove the legacy turn-taking index (see init_db)."""
    try:
        with connect() as conn:
            conn.execute(f"DROP INDEX IF EXISTS {ONE_IN_TRANSIT_INDEX}")
    except sqlite3.OperationalError:
        logger.warning("could not drop %s", ONE_IN_TRANSIT_INDEX,
                       exc_info=True)
        return False
    return True


# Back-compat alias for old tests/tools; now drops the index.
_ensure_one_in_transit_index = _drop_one_in_transit_index


def _recover_tombstones() -> dict:
    from . import tombstones as _tombstones
    return _tombstones.recover(
        erase=_erase_tombstone_target,
        isolate=_isolate_tombstone_target)


ACCOUNT_FIRST_BACKFILL_MIGRATION = "migration.account_first_backfill_v1"


def _migrate_columns() -> None:
    """Add columns to a pre-existing DB (fresh DBs already get them from
    SCHEMA). Idempotent: only adds what PRAGMA says is missing, so old
    data is never lost and old rows simply read NULL for the new fields
    (e.g. user_read_at / character_read_at are NULL until the event
    actually happens)."""
    additions: dict[str, list[tuple[str, str]]] = {
        "letters": [
            ("user_read_at", "TEXT"),
            ("character_read_at", "TEXT"),
            ("enclosed_photo", "TEXT"),
            ("sender_place", "TEXT"),
            ("sender_country", "TEXT"),
            ("recipient_place", "TEXT"),
            ("recipient_country", "TEXT"),
            ("cadence_state_snapshot", "TEXT"),
            ("cadence_gap_days_snapshot", "INTEGER"),
            ("one_outstanding_guard", "INTEGER NOT NULL DEFAULT 0"),
            ("is_account_first", "INTEGER NOT NULL DEFAULT 0"),
            ("expedited_at", "TEXT"),
            ("processing_lease_until", "TEXT"),
            ("processing_lease_token", "TEXT"),
            ("generation_metadata", "TEXT"),
        ],
        "characters": [
            ("interaction_personality", "TEXT"),
            ("work_content", "TEXT"),
            ("visual_color", "TEXT"),
            ("region_weights", "TEXT"),
            ("is_ai_persona", "INTEGER NOT NULL DEFAULT 0"),
            ("city", "TEXT"),
            ("motto", "TEXT"),
            ("photos", "TEXT"),
            ("candid_photos", "TEXT"),
            ("listing_status", "TEXT NOT NULL DEFAULT 'ready'"),
            ("name_en", "TEXT"),
            ("occupation_en", "TEXT"),
            ("city_en", "TEXT"),
            ("motto_en", "TEXT"),
            ("personality_en", "TEXT"),
            ("writing_style_en", "TEXT"),
            ("boundaries_en", "TEXT"),
            ("life_history_en", "TEXT"),
        ],
        "memories": [
            ("disabled", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "persona": [
            ("summary_source", "TEXT NOT NULL DEFAULT ''"),
            ("relationship_depth", "INTEGER NOT NULL DEFAULT 0"),
            ("interaction_familiarity", "REAL NOT NULL DEFAULT 0.2"),
            ("cadence_state", "TEXT NOT NULL DEFAULT 'active'"),
            ("cadence_gap_days", "INTEGER"),
            ("last_interaction_at", "TEXT"),
            ("summary_version", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "users": [
            ("display_name", "TEXT"),
            ("birth_date", "TEXT"),
            ("region_country", "TEXT"),
            ("region_state", "TEXT"),
        ],
        "devices": [
            ("birth_date", "TEXT"),
            ("token_version", "INTEGER NOT NULL DEFAULT 0"),
            ("region_country", "TEXT"),
            ("region_state", "TEXT"),
            ("region_source", "TEXT"),
        ],
        "consolidation_pending": [
            ("validated_result_enc", "TEXT"),
        ],
        "review_attempts": [
            ("next_retry_at", "TEXT"),
        ],
        "memory_settings": [
            ("embedding_enabled", "INTEGER NOT NULL DEFAULT 1"),
        ],
        "token_usage_ledger": [
            ("provider_total_tokens", "INTEGER"),
        ],
        "issue_characters": [
            ("is_carryover", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "entitlement_state": [
            ("ticket_anchor_last_seen_at", "TEXT"),
        ],
        "subscriptions": [
            ("last_notification_uuid", "TEXT"),
            ("last_notification_signed_date", "INTEGER"),
            ("period_started_at", "TEXT"),
        ],
    }
    with connect() as conn:
        for table, cols in additions.items():
            existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, coltype in cols:
                if name not in existing:
                    try:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {coltype}")
                    except sqlite3.OperationalError as exc:
                        # Concurrent process added it between the
                        # PRAGMA check and the ALTER: duplicate
                        # column is success if the column is now
                        # present, anything else still raises.
                        if "duplicate column" not in str(exc):
                            raise
                        now = {r[1] for r in conn.execute(
                            f"PRAGMA table_info({table})").fetchall()}
                        if name not in now:
                            raise
        # Backfill is_account_first for pre-existing letters ONCE,
        # guarded by a settings marker in the same transaction
        # (review P2): re-running on every startup would promote
        # the second letter after the flagged first is deleted.
        marker = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (ACCOUNT_FIRST_BACKFILL_MIGRATION,)).fetchone()
        if marker is None or marker["value"] != "1":
            conn.execute(
                "UPDATE letters SET is_account_first = 1"
                " WHERE direction = 'user'"
                " AND id IN (SELECT MIN(id) FROM letters"
                " WHERE direction = 'user' GROUP BY device_id)"
                " AND device_id NOT IN (SELECT device_id FROM letters"
                " WHERE is_account_first = 1)")
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, '1')"
                " ON CONFLICT(key) DO UPDATE SET value = '1'",
                (ACCOUNT_FIRST_BACKFILL_MIGRATION,))


def _migrate_persona_summary_versions() -> None:
    """Batch 5 backfill: a pre-existing persona summary becomes
    version 1 (sources_json NULL = provenance not recorded, so
    rollback to it is refused fail-closed). Idempotent."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT device_id, character_id, summary, summary_source"
            " FROM persona WHERE summary_version = 0 AND summary != ''"
        ).fetchall()
        for r in rows:
            conn.execute(
                "INSERT OR IGNORE INTO persona_summary_versions"
                " (device_id, character_id, version_no, summary,"
                "  summary_source, diff, sources_json, change_reason,"
                "  created_at) VALUES (?, ?, 1, ?, ?, '', 'null',"
                "  'legacy_backfill', ?)",
                (r["device_id"], r["character_id"],
                 r["summary"] if is_encrypted(r["summary"])
                 else encrypt_text(r["summary"]),
                 r["summary_source"] or "", _now_iso()))
            conn.execute(
                "UPDATE persona SET summary_version = 1"
                " WHERE device_id = ? AND character_id = ?"
                " AND summary_version = 0",
                (r["device_id"], r["character_id"]))

def _migrate_persona_last_interaction() -> None:
    """Batch 5 backfill (review P1): pre-existing personas have
    last_interaction_at NULL, so their first post-upgrade letter
    would read gap=None -> active and skip quiet/dormant entirely.
    Seed it from the latest user letter per (device, character).
    Idempotent: only NULL rows with letters are touched."""
    with connect() as conn:
        conn.execute(
            "UPDATE persona SET last_interaction_at = ("
            " SELECT MAX(l.created_at) FROM letters l"
            " WHERE l.device_id = persona.device_id"
            " AND l.character_id = persona.character_id"
            " AND l.direction = 'user')"
            " WHERE last_interaction_at IS NULL"
            " AND EXISTS (SELECT 1 FROM letters l"
            "  WHERE l.device_id = persona.device_id"
            "  AND l.character_id = persona.character_id"
            "  AND l.direction = 'user')")


def _migrate_character_age_nullable() -> None:
    """Old DBs have characters.age INTEGER NOT NULL; Ari (AI01) has no
    age. Rebuild the table with age nullable, preserving rows."""
    with connect() as conn:
        cols = conn.execute("PRAGMA table_info(characters)").fetchall()
        age_col = next((c for c in cols if c[1] == "age"), None)
        if not age_col or not age_col[3]:  # missing or already nullable
            return
        names = [c[1] for c in cols]
        conn.execute("ALTER TABLE characters RENAME TO characters_old")
        conn.execute(CHARACTERS_TABLE_SQL)
        common = [n for n in names]
        conn.execute(
            f"INSERT INTO characters ({','.join(common)})"
            f" SELECT {','.join(common)} FROM characters_old")
        conn.execute("DROP TABLE characters_old")


def _migrate_token_versions() -> None:
    """H1 one-time migration: bump every existing device's
    token_version by 1. Tokens issued before the expiry/version
    scheme existed were 3-segment and already fail the new parser,
    so this only matters for defence in depth — but it also makes
    the "all old tokens die on deploy" consequence explicit in the
    data, not just in the token format. Guarded by a settings marker
    so it runs exactly once, even across restarts/redeploys."""
    if get_setting("security.token_version_migrated", "") == "1":
        return
    with connect() as conn:
        conn.execute("UPDATE devices SET token_version = token_version + 1")
    set_setting("security.token_version_migrated", "1")


DOMESTIC_REMOVAL_MIGRATION = "migration.domestic_characters_removed_v1"


def _backup_db_before_migration() -> Path:
    """Snapshot the SQLite DB (online backup API) before a destructive
    one-time migration. Returns the backup path."""
    backup_dir = settings.DATA_DIR / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = backup_dir / f"pre-domestic-removal-{stamp}.db"
    src = sqlite3.connect(str(settings.DB_PATH))
    src.execute("PRAGMA foreign_keys=ON")
    try:
        dst = sqlite3.connect(str(dest))
        dst.execute("PRAGMA foreign_keys=ON")
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return dest


def _migrate_remove_domestic_characters() -> None:
    """One-time versioned migration (2026-12-20 user decision): delete
    domestic P01-P20 and dependent per-character data; overseas 21 are
    the only character set. Runs exactly once (settings marker);
    backs up the DB first when old rows actually exist; the delete is
    a single transaction so a failure leaves no half-deleted state.
    Ordinary startup seeding no longer purges anything."""
    if get_setting(DOMESTIC_REMOVAL_MIGRATION, "") == "1":
        return
    keep = [c["id"] for c in CHARACTERS]
    marks = ",".join("?" * len(keep))
    with connect() as conn:
        old = conn.execute(
            f"SELECT COUNT(*) FROM characters WHERE id NOT IN ({marks})",
            keep).fetchone()[0]
    if old:
        _backup_db_before_migration()
        with connect() as conn:
            # Batch 2 child rows first (FK order), when present:
            # sources -> control/anchor/usage -> revisions (after
            # clearing the circular current pointer) -> subjects.
            existing = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("memory_sources", "memory_control_events",
                          "memory_anchor", "memory_usage",
                          "correction_log"):
                if table in existing:
                    conn.execute(
                        f"DELETE FROM {table} WHERE character_id "
                        f"NOT IN ({marks})", keep)
            if "memory_revisions" in existing:
                conn.execute(
                    f"UPDATE memories SET current_revision_id = NULL "
                    f"WHERE character_id NOT IN ({marks})", keep)
                conn.execute(
                    f"DELETE FROM memory_revisions WHERE "
                    f"character_id NOT IN ({marks})", keep)
            if "memory_subjects" in existing:
                conn.execute(
                    f"DELETE FROM memory_subjects WHERE "
                    f"character_id NOT IN ({marks})", keep)
            for table in ("letters", "memories", "persona",
                          "relationships", "unlocks"):
                conn.execute(
                    f"DELETE FROM {table} WHERE character_id NOT IN ({marks})",
                    keep)
            conn.execute(
                f"DELETE FROM characters WHERE id NOT IN ({marks})", keep)
            remaining = conn.execute(
                f"SELECT COUNT(*) FROM characters WHERE id NOT IN ({marks})",
                keep).fetchone()[0]
            if remaining:
                raise RuntimeError(
                    "domestic character migration verification failed")
    set_setting(DOMESTIC_REMOVAL_MIGRATION, "1")


def _seed_characters() -> None:
    """Seed all 20 characters from app/characters.py (fixed text).
    Idempotent: existing rows are left alone so a future edit of the
    seed does not silently rewrite a live character — except the
    profile/photo fields (city/motto/photos/candid_photos/photo_url/
    photo_status), which are backfilled where they are still NULL /
    "pending" / placeholders, because no live data ever lived in them.
    This is what heals an already-deployed DB whose rows were seeded
    when photos were still pending — and what INSERTs P06–P20 into an
    old DB that only has P01–P05 (INSERT OR IGNORE adds the missing
    rows; the P01–P05 rows are untouched)."""
    with connect() as conn:
        for c in CHARACTERS:
            conn.execute(
                "INSERT OR IGNORE INTO characters"
                " (id, name, age, gender, occupation, appearance, personality,"
                "  hobbies, writing_style, interaction_personality, work_content, visual_color, region_weights, topics, boundaries, life_history,"
                "  photo_prompt, photo_url, photo_status, city, motto, photos,"
                "  candid_photos, relationship, unlocked_by_default, is_ai_persona)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    c["id"], c["name"], c["age"], c["gender"], c["occupation"],
                    c["appearance"], c["personality"],
                    json.dumps(c["hobbies"], ensure_ascii=False),
                    c["writing_style"],
                    c.get("interaction_personality"),
                    c.get("work_content"),
                    c.get("visual_color"),
                    json.dumps(c.get("region_weights") or {}, ensure_ascii=False),
                    json.dumps(c["topics"], ensure_ascii=False),
                    c["boundaries"], c["life_history"], c["photo_prompt"],
                    c["photo_url"], c["photo_status"],
                    c.get("city"),
                    c.get("motto"),
                    json.dumps(c.get("photos") or placeholder_photos(), ensure_ascii=False),
                    json.dumps(c.get("candid_photos") or [], ensure_ascii=False),
                    c["relationship"],
                    1 if c["unlocked_by_default"] else 0,
                    1 if c.get("is_ai_persona") else 0,
                ),
            )
            conn.execute(
                "UPDATE characters SET work_content = ?, visual_color = ?,"
                " region_weights = ? WHERE id = ? AND (work_content IS NULL"
                " OR visual_color IS NULL OR region_weights IS NULL)",
                (c.get("work_content"), c.get("visual_color"),
                 json.dumps(c.get("region_weights") or {}, ensure_ascii=False),
                 c["id"]),
            )
            conn.execute(
                "UPDATE characters SET interaction_personality = ?"
                " WHERE id = ? AND (interaction_personality IS NULL"
                " OR interaction_personality = '')",
                (c.get("interaction_personality"), c["id"]),
            )
            # Heal rows seeded before photos were final: the public
            # About text must never say the photo is still pending.
            conn.execute(
                "UPDATE characters SET appearance = ? WHERE id = ?"
                " AND (appearance LIKE '%待生成%'"
                " OR appearance LIKE '%尚无照片%')",
                (c["appearance"], c["id"]),
            )
            if c["id"] == "AI01":
                conn.execute(
                    "UPDATE characters SET city = ? WHERE id = 'AI01'"
                    " AND city LIKE '%无固定地理位置%'",
                    (c.get("city"),),
                )
            conn.execute(
                "UPDATE characters SET city = ?, motto = ?, photos = ?,"
                " candid_photos = ?, photo_url = ?, photo_status = ?"
                " WHERE id = ? AND (city IS NULL OR motto IS NULL OR photos IS NULL"
                " OR candid_photos IS NULL OR photo_url IS NULL"
                " OR photo_status = 'pending'"
                " OR photos LIKE '%\"is_placeholder\": true%')",
                (
                    c.get("city"),
                    c.get("motto"),
                    json.dumps(c.get("photos") or placeholder_photos(), ensure_ascii=False),
                    json.dumps(c.get("candid_photos") or [], ensure_ascii=False),
                    c["photo_url"],
                    c["photo_status"],
                    c["id"],
                ),
            )


def _migrate_encryption() -> None:
    specs = [
        ("letters", "id", "text"),
        ("memories", "id", "text"),
    ]
    with connect() as conn:
        for table, id_col, text_col in specs:
            rows = conn.execute(f"SELECT {id_col}, {text_col} FROM {table}").fetchall()
            for r in rows:
                val = r[text_col]
                if val and not is_encrypted(val):
                    conn.execute(
                        f"UPDATE {table} SET {text_col} = ? WHERE {id_col} = ?",
                        (encrypt_text(val), r[id_col]),
                    )
        for r in conn.execute(
            "SELECT device_id, character_id, summary FROM persona"
        ).fetchall():
            if r["summary"] and not is_encrypted(r["summary"]):
                conn.execute(
                    "UPDATE persona SET summary = ? WHERE device_id = ? AND character_id = ?",
                    (encrypt_text(r["summary"]), r["device_id"], r["character_id"]),
                )
        # Batch 5 summary archive bodies/diffs are encrypted too.
        for r in conn.execute(
            "SELECT device_id, character_id, version_no, summary, diff"
            " FROM persona_summary_versions"
        ).fetchall():
            for col in ("summary", "diff"):
                if r[col] and not is_encrypted(r[col]):
                    conn.execute(
                        f"UPDATE persona_summary_versions SET {col} = ?"
                        " WHERE device_id = ? AND character_id = ?"
                        " AND version_no = ?",
                        (encrypt_text(r[col]), r["device_id"],
                         r["character_id"], r["version_no"]))


# ---- Batch 2: immutable memory revisions (定稿 §2.1/§3.4) ----

class MemoryCASConflict(RuntimeError):
    """The current-revision pointer moved under a writer that based
    its change on the old revision. The writer must retry against
    the new current revision or mark the proposal disputed — never
    silently overwrite (定稿 §2.1 并发防护)."""


def _parse_ts(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text + "T00:00:00+00:00")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_ms(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(
        timespec="milliseconds")


def _next_system_from(previous: str | None) -> str:
    """system_from algorithm (定稿 §2.1): UTC, millisecond
    precision, strictly increasing per memory —
    max(now, previous + 1ms) absorbs clock rollback and
    same-millisecond collisions."""
    now = datetime.now(timezone.utc)
    prev = _parse_ts(previous)
    if prev is not None and prev + timedelta(milliseconds=1) > now:
        now = prev + timedelta(milliseconds=1)
    return _format_ms(now)


_REVISION_FIELDS = (
    "kind", "text", "entity", "fact_key", "subject_id", "valid_from",
    "valid_to", "valid_until", "event_time", "time_precision",
    "confidence", "importance", "emotion", "status", "superseded_by",
    "update_reason",
)


def _insert_revision(conn, *, memory_id: int, device_id: str,
                     character_id: str, fields: dict,
                     expected_current_revision_id,
                     change_reason: str,
                     text_is_encrypted: bool = False,
                     recorded_at: str | None = None,
                     system_from: str | None = None,
                     source_run_id: str | None = None,
                     migration_batch_id: str | None = None) -> int:
    """Append one immutable revision and CAS-move the current
    pointer, inside the caller's transaction. There is deliberately
    NO update path for memory_revisions anywhere in the codebase:
    a committed revision's fields never change (定稿 §2.1).

    ``fields`` carries fact fields; text is plaintext unless
    text_is_encrypted (migration copying legacy ciphertext).
    Raises MemoryCASConflict when the pointer is not the expected
    one; the caller rolls back, so no orphan revision survives."""
    prev = conn.execute(
        "SELECT revision_no, system_from FROM memory_revisions"
        " WHERE memory_id = ? ORDER BY revision_no DESC LIMIT 1",
        (memory_id,)).fetchone()
    revision_no = int(prev["revision_no"]) + 1 if prev else 1
    now = _now_iso()
    text_value = fields["text"] if text_is_encrypted \
        else encrypt_text(fields["text"])
    cur = conn.execute(
        "INSERT INTO memory_revisions (memory_id, device_id,"
        " character_id, revision_no, kind, text, entity, fact_key,"
        " subject_id, valid_from, valid_to, valid_until, event_time,"
        " time_precision, confidence, importance, emotion, status,"
        " superseded_by, update_reason, recorded_at, system_from,"
        " change_reason, source_run_id, migration_batch_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (memory_id, device_id, character_id, revision_no,
         fields.get("kind") or "note", text_value,
         fields.get("entity") or "user",
         fields.get("fact_key") or "other",
         fields.get("subject_id"), fields.get("valid_from"),
         fields.get("valid_to"), fields.get("valid_until"),
         fields.get("event_time"), fields.get("time_precision"),
         fields.get("confidence") or "medium",
         normalize_importance(fields.get("importance", 0.5)),
         fields.get("emotion"), fields.get("status") or "active",
         fields.get("superseded_by"), fields.get("update_reason"),
         recorded_at or now,
         system_from or _next_system_from(
             prev["system_from"] if prev else None),
         change_reason, source_run_id, migration_batch_id))
    revision_id = cur.lastrowid
    # CAS pointer move + legacy cache sync, same transaction.
    if expected_current_revision_id is None:
        cas = conn.execute(
            "UPDATE memories SET current_revision_id = ?, kind = ?,"
            " text = ?, emotion = ?, updated_at = ?"
            " WHERE id = ? AND current_revision_id IS NULL",
            (revision_id, fields.get("kind") or "note", text_value,
             fields.get("emotion"), now, memory_id))
    else:
        cas = conn.execute(
            "UPDATE memories SET current_revision_id = ?, kind = ?,"
            " text = ?, emotion = ?, updated_at = ?"
            " WHERE id = ? AND current_revision_id = ?",
            (revision_id, fields.get("kind") or "note", text_value,
             fields.get("emotion"), now, memory_id,
             int(expected_current_revision_id)))
    if cas.rowcount != 1:
        raise MemoryCASConflict(
            f"memory {memory_id} current revision moved "
            f"(expected {expected_current_revision_id!r})")
    if fields.get("importance") is not None:
        conn.execute(
            "UPDATE memories SET importance = ? WHERE id = ?",
            (normalize_importance(fields["importance"]), memory_id))
    conn.execute(
        "INSERT OR IGNORE INTO memory_anchor (memory_id, device_id,"
        " character_id, anchor, updated_at) VALUES (?, ?, ?, 0, ?)",
        (memory_id, device_id, character_id, now))
    # Batch 4 (定稿 §4): a new revision invalidates vectors bound
    # to older revisions — only the current revision may recall,
    # and a PATCHed text is re-embedded by backfill or stays
    # keyword-only, never scored by the old text's vector.
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table'"
            " AND name = 'memory_embeddings'").fetchone():
        conn.execute(
            "DELETE FROM memory_embeddings WHERE memory_id = ?"
            " AND revision_id != ?", (memory_id, revision_id))
    if (fields.get("status") or "active") in (
            "superseded", "historical", "resolved", "disputed"):
        _set_anchor_conn(conn, memory_id, device_id, character_id,
                         0, reason="lifecycle_status")
    return revision_id


def _set_anchor_conn(conn, memory_id: int, device_id: str,
                     character_id: str, anchor: int,
                     reason: str | None = None) -> None:
    """Set anchor residence + append the change log (定稿 §4),
    inside the caller's transaction. No-op when already matching."""
    row = conn.execute(
        "SELECT anchor FROM memory_anchor WHERE memory_id = ?",
        (memory_id,)).fetchone()
    now = _now_iso()
    if row is None:
        conn.execute(
            "INSERT INTO memory_anchor (memory_id, device_id,"
            " character_id, anchor, updated_at, reason)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (memory_id, device_id, character_id, anchor, now, reason))
    elif int(row[0]) == anchor:
        return
    else:
        conn.execute(
            "UPDATE memory_anchor SET anchor = ?, updated_at = ?,"
            " reason = ? WHERE memory_id = ?",
            (anchor, now, reason, memory_id))
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table'"
            " AND name = 'memory_anchor_events'").fetchone():
        conn.execute(
            "INSERT INTO memory_anchor_events (memory_id, device_id,"
            " character_id, anchor, reason, recorded_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (memory_id, device_id, character_id, anchor, reason, now))


def _current_revision(conn, memory_id: int) -> dict | None:
    row = conn.execute(
        "SELECT r.* FROM memories m JOIN memory_revisions r"
        " ON r.revision_id = m.current_revision_id"
        " WHERE m.id = ?", (memory_id,)).fetchone()
    return dict(row) if row else None


def _ensure_current_revision(conn, memory: dict) -> dict:
    """Backfill a legacy raw-inserted memory (NULL pointer) with
    its first revision, inside the caller's transaction. Returns
    the current revision dict."""
    current = _current_revision(conn, memory["id"])
    if current is not None:
        return current
    created = memory.get("created_at") or _now_iso()
    revision_id = _insert_revision(
        conn, memory_id=memory["id"], device_id=memory["device_id"],
        character_id=memory["character_id"],
        fields={"kind": memory.get("kind") or "note",
                "text": memory.get("text") or "",
                "entity": "user", "fact_key": "other",
                "confidence": "medium", "status": "active",
                "importance": memory.get("importance", 0.5),
                "emotion": memory.get("emotion")},
        expected_current_revision_id=None,
        change_reason="migration", text_is_encrypted=True,
        recorded_at=created,
        system_from=_format_ms(_parse_ts(created)
                               or datetime.now(timezone.utc)),
        migration_batch_id="batch2-legacy-v1")
    return dict(conn.execute(
        "SELECT * FROM memory_revisions WHERE revision_id = ?",
        (revision_id,)).fetchone())


def _get_or_create_subject(conn, device_id: str, character_id: str,
                           label: str) -> int:
    """Stable subject_id for a multi-value object (定稿 §2.1):
    the same label under the same (device, character) reuses one
    subject across memories; the label itself is encrypted, the
    lookup key is a keyed digest."""
    label = (label or "").strip()
    digest = hmac_digest(f"{device_id}\x00{character_id}\x00{label}")
    row = conn.execute(
        "SELECT subject_id FROM memory_subjects WHERE device_id = ?"
        " AND character_id = ? AND subject_label_hash = ?"
        " AND deleted_at IS NULL",
        (device_id, character_id, digest)).fetchone()
    if row:
        return int(row["subject_id"])
    cur = conn.execute(
        "INSERT INTO memory_subjects (device_id, character_id,"
        " subject_label, subject_label_hash, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (device_id, character_id, encrypt_text(label), digest,
         _now_iso()))
    return int(cur.lastrowid)


def _add_memory_source(conn, *, memory_id: int, revision_id: int,
                       device_id: str, character_id: str,
                       letter_id: int, evidence_type: str = "direct",
                       evidence_span: str | None = None) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO memory_sources (memory_id,"
        " revision_id, device_id, character_id, source_letter_id,"
        " evidence_type, evidence_span, recorded_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (memory_id, revision_id, device_id, character_id,
         int(letter_id), evidence_type,
         encrypt_text(evidence_span) if evidence_span else None,
         _now_iso()))


def _inherit_memory_sources_conn(conn, *, memory_id: int,
                                 from_revision_id: int,
                                 to_revision_id: int) -> None:
    """Carry the previous revision's evidence rows onto a new
    revision (dual-review P1-2: a user_edit minting a revision
    must not silently drop the memory's provenance — deleting a
    source letter afterwards still has to re-evaluate it).
    Ciphertext evidence_span is copied verbatim, never
    re-encrypted."""
    conn.execute(
        "INSERT OR IGNORE INTO memory_sources (memory_id,"
        " revision_id, device_id, character_id, source_letter_id,"
        " evidence_type, evidence_span, recorded_at)"
        " SELECT memory_id, ?, device_id, character_id,"
        " source_letter_id, evidence_type, evidence_span, ?"
        " FROM memory_sources WHERE revision_id = ?"
        " AND memory_id = ?",
        (to_revision_id, _now_iso(), from_revision_id, memory_id))


def _table_columns(conn, table: str) -> list[str]:
    return [r[1] for r in conn.execute(
        f"PRAGMA table_info({table})").fetchall()]


def _table_sql(conn, table: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table'"
        " AND name = ?", (table,)).fetchone()
    return (row[0] or "") if row else ""


def _exec_ddl(conn, ddl: str) -> None:
    # executescript() would implicitly commit the caller's
    # transaction; execute statement by statement instead.
    for statement in ddl.split(";\n"):
        statement = statement.strip()
        if statement:
            conn.execute(statement)


def _backfill_legacy_memories(conn) -> int:
    rows = conn.execute(
        "SELECT * FROM memories WHERE current_revision_id IS NULL"
        " ORDER BY id").fetchall()
    for row in rows:
        _ensure_current_revision(conn, dict(row))
    conn.execute(
        "INSERT OR IGNORE INTO memory_anchor (memory_id, device_id,"
        " character_id, anchor, updated_at)"
        " SELECT id, device_id, character_id, 0, created_at"
        " FROM memories")
    return len(rows)


def _batch2_table_ddl(name: str, new_name: str) -> str:
    for statement in MEMORY_BATCH2_DDL.split(";\n"):
        statement = statement.strip()
        if statement.startswith(
                f"CREATE TABLE IF NOT EXISTS {name} "):
            return statement.replace(
                f"CREATE TABLE IF NOT EXISTS {name} ",
                f"CREATE TABLE {new_name} ", 1)
    raise RuntimeError(f"no Batch 2 DDL for {name}")


def _migrate_usage_correction_fks(conn) -> bool:
    """Dual-review migration: memory_usage / correction_log gain
    tenant composite FKs (letter/revision/correction and
    target/new-revision). CREATE TABLE IF NOT EXISTS cannot alter
    the already-deployed Batch 2 tables, so rebuild them in one
    transaction (FK OFF per the SQLite rebuild procedure,
    foreign_key_check before commit). Pre-existing references
    that cannot satisfy the new FKs are sanitized, not fatal:
    a usage row pointing at a deleted/foreign letter, revision
    or correction has that pointer NULLed (the audit row itself
    is kept); a correction log aimed at a missing/foreign memory
    keeps the attempted id in attempted_target_memory_id with
    target NULLed. Usage rows whose memory itself is gone are
    dropped. Idempotent. Caller conn must be autocommit."""
    usage_sql = re.sub(r"\s+", " ", _table_sql(conn, "memory_usage"))
    correction_sql = re.sub(
        r"\s+", " ", _table_sql(conn, "correction_log"))
    if ("REFERENCES correction_log" in usage_sql
            and "REFERENCES letters" in usage_sql
            and "REFERENCES memories" in correction_sql
            and "attempted_target_memory_id" in correction_sql):
        return False
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        if "attempted_target_memory_id" not in _table_columns(
                conn, "correction_log"):
            conn.execute(
                "ALTER TABLE correction_log ADD COLUMN"
                " attempted_target_memory_id INTEGER")
        conn.execute(
            "UPDATE correction_log SET"
            " attempted_target_memory_id = target_memory_id"
            " WHERE attempted_target_memory_id IS NULL")
        conn.execute(
            "UPDATE correction_log SET target_memory_id = NULL,"
            " new_revision_id = NULL WHERE target_memory_id"
            " IS NOT NULL AND NOT EXISTS (SELECT 1 FROM memories m"
            " WHERE m.id = correction_log.target_memory_id"
            " AND m.device_id = correction_log.device_id"
            " AND m.character_id = correction_log.character_id)")
        conn.execute(
            "UPDATE correction_log SET new_revision_id = NULL"
            " WHERE new_revision_id IS NOT NULL AND NOT EXISTS"
            " (SELECT 1 FROM memory_revisions r"
            " WHERE r.revision_id = correction_log.new_revision_id"
            " AND r.memory_id = correction_log.target_memory_id"
            " AND r.device_id = correction_log.device_id"
            " AND r.character_id = correction_log.character_id)")
        conn.execute(
            "DELETE FROM memory_usage WHERE NOT EXISTS"
            " (SELECT 1 FROM memories m"
            " WHERE m.id = memory_usage.memory_id"
            " AND m.device_id = memory_usage.device_id"
            " AND m.character_id = memory_usage.character_id)")
        conn.execute(
            "UPDATE memory_usage SET letter_id = NULL"
            " WHERE letter_id IS NOT NULL AND NOT EXISTS"
            " (SELECT 1 FROM letters l"
            " WHERE l.id = memory_usage.letter_id"
            " AND l.device_id = memory_usage.device_id"
            " AND l.character_id = memory_usage.character_id)")
        conn.execute(
            "UPDATE memory_usage SET revision_id = NULL"
            " WHERE revision_id IS NOT NULL AND NOT EXISTS"
            " (SELECT 1 FROM memory_revisions r"
            " WHERE r.revision_id = memory_usage.revision_id"
            " AND r.memory_id = memory_usage.memory_id"
            " AND r.device_id = memory_usage.device_id"
            " AND r.character_id = memory_usage.character_id)")
        conn.execute(
            "UPDATE memory_usage SET correction_id = NULL"
            " WHERE correction_id IS NOT NULL AND NOT EXISTS"
            " (SELECT 1 FROM correction_log c"
            " WHERE c.correction_id = memory_usage.correction_id"
            " AND c.device_id = memory_usage.device_id"
            " AND c.character_id = memory_usage.character_id)")
        for name in ("correction_log", "memory_usage"):
            conn.execute(_batch2_table_ddl(name, f"{name}_new"))
            old_cols = _table_columns(conn, name)
            new_cols = [c for c in _table_columns(conn, f"{name}_new")
                        if c in old_cols]
            conn.execute(
                f"INSERT INTO {name}_new ({','.join(new_cols)})"
                f" SELECT {','.join(new_cols)} FROM {name}")
        conn.execute("DROP TABLE memory_usage")
        conn.execute("DROP TABLE correction_log")
        conn.execute(
            "ALTER TABLE correction_log_new RENAME TO correction_log")
        conn.execute(
            "ALTER TABLE memory_usage_new RENAME TO memory_usage")
        violations = conn.execute(
            "PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(
                "usage/correction FK migration foreign_key_check "
                f"failed: {len(violations)} violation(s)")
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    return True


def _migrate_memory_revisions() -> None:
    """Batch 2 migration (定稿 §3.4): rebuild letters/memories with
    composite uniques + circular FK when coming from a pre-Batch-2
    schema, create the revision/subject/source/control/anchor/
    usage/correction tables, and migrate every existing memory to
    its first revision (anchor=0, confidence=medium, status=active,
    entity=user, ciphertext copied verbatim — zero loss).
    Idempotent: an already-migrated DB only backfills NULL-pointer
    legacy rows. The rebuild runs in one transaction with
    foreign_keys OFF (SQLite table-rebuild procedure) and verifies
    PRAGMA foreign_key_check before commit."""
    conn = connect()
    conn.isolation_level = None
    try:
        memory_cols = _table_columns(conn, "memories")
        letters_sql = re.sub(r"\s+", " ", _table_sql(conn, "letters"))
        memories_sql = re.sub(r"\s+", " ", _table_sql(conn, "memories"))
        needs_rebuild = (
            "current_revision_id" not in memory_cols
            or "UNIQUE (id, device_id, character_id)" not in letters_sql
            or "UNIQUE (id, device_id, character_id)" not in memories_sql)
        if not needs_rebuild:
            _exec_ddl(conn, MEMORY_BATCH2_DDL)
            _migrate_usage_correction_fks(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                _backfill_legacy_memories(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            return
        # A rebuild must never silently drop Batch 2 data: child
        # tables may exist only as empty shells from an interrupted
        # earlier attempt.
        existing = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("memory_revisions", "memory_sources",
                      "memory_subjects", "memory_control_events",
                      "memory_anchor", "memory_usage",
                      "correction_log", "memory_embeddings",
                      "memory_anchor_events"):
            if table in existing:
                count = conn.execute(
                    f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                if count:
                    raise RuntimeError(
                        f"Batch 2 migration: {table} already holds "
                        f"{count} rows but parent tables are "
                        "pre-Batch-2; refusing to rebuild")
        letter_cols = _table_columns(conn, "letters")
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("BEGIN IMMEDIATE")
            for table in ("memory_sources", "memory_control_events",
                          "memory_anchor", "memory_usage",
                          "memory_revisions", "memory_subjects",
                          "correction_log", "memory_embeddings",
                          "memory_anchor_events"):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.execute(_letters_table_sql("letters_new"))
            new_letter_cols = [c for c in _table_columns(
                conn, "letters_new") if c in letter_cols]
            conn.execute(
                f"INSERT INTO letters_new ({','.join(new_letter_cols)})"
                f" SELECT {','.join(new_letter_cols)} FROM letters")
            conn.execute(_memories_table_sql("memories_new"))
            new_memory_cols = [c for c in _table_columns(
                conn, "memories_new")
                if c in memory_cols and c != "current_revision_id"]
            conn.execute(
                f"INSERT INTO memories_new ({','.join(new_memory_cols)})"
                f" SELECT {','.join(new_memory_cols)} FROM memories")
            conn.execute("DROP TABLE memories")
            conn.execute("DROP TABLE letters")
            conn.execute("ALTER TABLE letters_new RENAME TO letters")
            conn.execute("ALTER TABLE memories_new RENAME TO memories")
            _exec_ddl(conn, MEMORY_BATCH2_DDL)
            _backfill_legacy_memories(conn)
            violations = conn.execute(
                "PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(
                    f"Batch 2 migration foreign_key_check failed: "
                    f"{len(violations)} violation(s)")
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")
    finally:
        conn.close()


def _decrypt_row(row: dict | None, field: str = "text") -> dict | None:
    if row is not None and row.get(field):
        row[field] = decrypt_or_keep(row[field])
    return row


def _decrypt_rows(rows: list[dict], field: str = "text") -> list[dict]:
    return [_decrypt_row(dict(r), field) for r in rows]


def _today() -> str:
    return date.today().isoformat()


def _parse_dt(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---- settings ----

def get_setting(key: str, default: str = "") -> str:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is not None:
        return row["value"]
    return DEFAULT_SETTINGS.get(key, default)


def get_all_settings() -> dict[str, str]:
    out = dict(DEFAULT_SETTINGS)
    with connect() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    for r in rows:
        out[r["key"]] = r["value"]
    return out


def set_setting(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def set_settings(values: dict[str, str]) -> None:
    with connect() as conn:
        conn.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            [(k, v) for k, v in values.items()],
        )


def try_initialize_admin_password(password_hash: str) -> bool:
    """Atomically set the admin password hash iff none is set yet.

    First-time setup only: the check and the write happen inside
    one BEGIN IMMEDIATE transaction, so two concurrent setup
    requests cannot both win (the loser sees the winner's hash
    and returns False) and an already-initialized deployment —
    production included — can never be re-initialized through
    this path. An absent row or an empty value counts as unset.
    Returns True when this call performed the initialization."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'admin.password_hash'"
        ).fetchone()
        if row is not None and row["value"]:
            conn.rollback()
            return False
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('admin.password_hash', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (password_hash,),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def get_or_create_jwt_secret() -> str:
    import os

    env_secret = os.environ.get("JWT_SECRET", "")
    if env_secret:
        return env_secret
    secret = get_setting("auth.jwt_secret", "")
    if not secret:
        secret = secrets.token_hex(32)
        set_setting("auth.jwt_secret", secret)
    return secret


# ---- admin sessions ----

SESSION_TTL_SECONDS = 7 * 24 * 3600


def create_admin_session() -> tuple[str, int]:
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=SESSION_TTL_SECONDS)
    with connect() as conn:
        conn.execute(
            "INSERT INTO admin_sessions (token, created_at, expires_at) VALUES (?, ?, ?)",
            (token, now.isoformat(), expires.isoformat()),
        )
    return token, SESSION_TTL_SECONDS


def admin_session_valid(token: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT expires_at FROM admin_sessions WHERE token = ?", (token,)
        ).fetchone()
    if not row:
        return False
    try:
        expires = datetime.fromisoformat(row["expires_at"])
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) < expires


def delete_admin_session(token: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM admin_sessions WHERE token = ?", (token,))


def delete_admin_sessions_except(token: str) -> None:
    """Revoke every admin session except the given one (e.g. after a
    password change: the session that made the change stays valid, all
    other logins are signed out)."""
    with connect() as conn:
        conn.execute("DELETE FROM admin_sessions WHERE token != ?", (token,))


# ---- admin audit log (append-only) ----

AUDIT_ACTIONS = {"letter_view", "letter_view_failed", "letter_export",
                 "journal_event_create", "journal_event_transition",
                 "journal_disclosure_grant"}

AUDIT_COLUMNS = "id, created_at, operator, action, letter_id, reason, note, result"


def record_audit_log(
    operator: str, action: str, letter_id: int | None, reason: str,
    result: str, note: str | None = None,
) -> dict:
    """Append one audit row. Raises on failure — callers treat a failed
    audit write as a refusal of the view itself (never view without a
    log row). The log never stores letter content: `reason`/`note` are
    operator-supplied metadata only, and callers must not copy letter
    text into them."""
    if action not in AUDIT_ACTIONS:
        raise ValueError(f"unknown audit action: {action}")
    now = _now_iso()
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO admin_audit_log (created_at, operator, action,"
            " letter_id, reason, note, result) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (now, operator, action, letter_id, reason, note, result),
        )
        row_id = cur.lastrowid
    return get_audit_log(row_id)


def get_audit_log(row_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            f"SELECT {AUDIT_COLUMNS} FROM admin_audit_log WHERE id = ?",
            (row_id,),
        ).fetchone()
    return dict(row) if row else None


def list_audit_logs(
    letter_id: int | None = None, since: str | None = None,
    until: str | None = None, limit: int = 100,
) -> list[dict]:
    """Audit rows, newest first. Filterable by letter id and time range.
    There is deliberately NO delete_audit_log function."""
    q = f"SELECT {AUDIT_COLUMNS} FROM admin_audit_log WHERE 1 = 1"
    params: list = []
    if letter_id is not None:
        q += " AND letter_id = ?"
        params.append(letter_id)
    if since:
        q += " AND created_at >= ?"
        params.append(since)
    if until:
        q += " AND created_at <= ?"
        params.append(until)
    q += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(limit, 500)))
    with connect() as conn:
        rows = conn.execute(q, params).fetchall()
    return [dict(r) for r in rows]


# ---- letter metadata for the audited admin view ----

def _device_digest(device_id: str) -> str:
    """Short digest of a device id for admin lists — the full device id
    is never shown in the admin console."""
    return hashlib.sha256((device_id or "").encode("utf-8")).hexdigest()[:12]


LETTER_META_COLUMNS = (
    "id, device_id, character_id, direction, status, reply_due_at,"
    " is_first, ai_generated, created_at, replied_at"
)


def _letter_meta(row: dict) -> dict:
    d = dict(row)
    d["device_digest"] = _device_digest(d.pop("device_id"))
    d["is_first"] = bool(d.get("is_first"))
    d["ai_generated"] = bool(d.get("ai_generated"))
    return d


def list_letter_metadata(
    character_id: str | None = None, direction: str | None = None,
    status: str | None = None, device_digest: str | None = None,
    since: str | None = None, until: str | None = None, limit: int = 100,
) -> list[dict]:
    """Metadata-only letter list for the admin console. The `text`
    column is never selected here, so letter content cannot leak
    through this path even by accident."""
    q = f"SELECT {LETTER_META_COLUMNS} FROM letters WHERE 1 = 1"
    params: list = []
    if character_id:
        q += " AND character_id = ?"
        params.append(character_id)
    if direction:
        q += " AND direction = ?"
        params.append(direction)
    if status:
        q += " AND status = ?"
        params.append(status)
    if since:
        q += " AND created_at >= ?"
        params.append(since)
    if until:
        q += " AND created_at <= ?"
        params.append(until)
    q += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(limit, 500)))
    with connect() as conn:
        rows = conn.execute(q, params).fetchall()
    out = [_letter_meta(dict(r)) for r in rows]
    if device_digest:
        out = [d for d in out if d["device_digest"] == device_digest]
    return out


def get_letter_raw(letter_id: int) -> dict | None:
    """One letter row WITH its encrypted `text` token (still encrypted
    — callers decrypt in memory only after writing the audit row).
    Returns the metadata dict plus `text_encrypted`; never plaintext."""
    with connect() as conn:
        row = conn.execute(
            f"SELECT {LETTER_META_COLUMNS}, text FROM letters WHERE id = ?",
            (letter_id,),
        ).fetchone()
    if not row:
        return None
    d = _letter_meta(dict(row))
    d["text_encrypted"] = row["text"]
    return d


# ---- seed messages / activities ----

def _seed_content() -> None:
    with connect() as conn:
        msg_count = conn.execute("SELECT COUNT(*) FROM admin_messages").fetchone()[0]
        act_count = conn.execute("SELECT COUNT(*) FROM admin_activities").fetchone()[0]
        if msg_count == 0:
            for m in _load_seed_json("messages.json"):
                conn.execute(
                    "INSERT OR IGNORE INTO admin_messages"
                    " (id, title, body, audience, active, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (str(m.get("id", "")), m.get("title", ""), m.get("body", ""),
                     m.get("audience", "all"), 1 if m.get("active", True) else 0,
                     m.get("created_at", _today())),
                )
        if act_count == 0:
            for a in _load_seed_json("activities.json"):
                conn.execute(
                    "INSERT OR IGNORE INTO admin_activities"
                    " (id, title, body, image_url, start_at, end_at, active)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (str(a.get("id", "")), a.get("title", ""), a.get("body", ""),
                     a.get("image_url"), a.get("start_at"), a.get("end_at"),
                     1 if a.get("active", True) else 0),
                )


def _load_seed_json(name: str) -> list[dict]:
    path = settings.DATA_DIR / name
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (ValueError, OSError):
        return []


def list_messages(include_inactive: bool = False) -> list[dict]:
    with connect() as conn:
        q = "SELECT id, title, body, audience, active, created_at FROM admin_messages"
        if not include_inactive:
            q += " WHERE active = 1"
        q += " ORDER BY created_at DESC, id DESC"
        return [dict(r) for r in conn.execute(q).fetchall()]


def create_message(title: str, body: str, audience: str = "all") -> dict:
    msg_id = f"msg-{secrets.token_hex(4)}"
    now = datetime.now(timezone.utc).isoformat()
    with connect() as conn:
        conn.execute(
            "INSERT INTO admin_messages (id, title, body, audience, active, created_at)"
            " VALUES (?, ?, ?, ?, 1, ?)",
            (msg_id, title, body, audience, now),
        )
    return get_message(msg_id)


def get_message(msg_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT id, title, body, audience, active, created_at FROM admin_messages WHERE id = ?",
            (msg_id,),
        ).fetchone()
    return dict(row) if row else None


def update_message(msg_id: str, fields: dict) -> dict | None:
    allowed = {"title", "body", "audience", "active"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return get_message(msg_id)
    sql = "UPDATE admin_messages SET " + ", ".join(f"{k} = ?" for k in sets) + " WHERE id = ?"
    with connect() as conn:
        conn.execute(sql, (*sets.values(), msg_id))
    return get_message(msg_id)


def delete_message(msg_id: str) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM admin_messages WHERE id = ?", (msg_id,))
        return cur.rowcount > 0


def list_activities(include_inactive: bool = False) -> list[dict]:
    with connect() as conn:
        q = "SELECT id, title, body, image_url, start_at, end_at, active FROM admin_activities"
        if not include_inactive:
            q += " WHERE active = 1"
        q += " ORDER BY id"
        return [dict(r) for r in conn.execute(q).fetchall()]


def create_activity(fields: dict) -> dict:
    act_id = fields.get("id") or f"act-{secrets.token_hex(4)}"
    with connect() as conn:
        conn.execute(
            "INSERT INTO admin_activities (id, title, body, image_url, start_at, end_at, active)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (act_id, fields.get("title", ""), fields.get("body", ""),
             fields.get("image_url"), fields.get("start_at"), fields.get("end_at"),
             1 if fields.get("active", True) else 0),
        )
    return get_activity(act_id)


def get_activity(act_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT id, title, body, image_url, start_at, end_at, active FROM admin_activities WHERE id = ?",
            (act_id,),
        ).fetchone()
    return dict(row) if row else None


def update_activity(act_id: str, fields: dict) -> dict | None:
    allowed = {"title", "body", "image_url", "start_at", "end_at", "active"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return get_activity(act_id)
    sql = "UPDATE admin_activities SET " + ", ".join(f"{k} = ?" for k in sets) + " WHERE id = ?"
    with connect() as conn:
        conn.execute(sql, (*sets.values(), act_id))
    return get_activity(act_id)


def delete_activity(act_id: str) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM admin_activities WHERE id = ?", (act_id,))
        return cur.rowcount > 0


# ---- devices (age gate) ----
# New registrations have exactly ONE path:
# - birth_date: strict YYYY-MM-DD, never a future date, and the
#   registrant must be 18+ on the day of registration. The birth
#   date is Fernet-encrypted at rest (same level as
#   emergency_contact) and is NEVER returned by any read path —
#   callers only ever see `is_adult` / `has_birth_date`.
# The legacy age-only path (14+ gate, 14-17 minor_mode) is CLOSED
# for new devices: an `age` number without a birth date is refused
# outright (birth_date_required), whatever the number says — a
# self-declared age was never a meaningful gate for minors.
# The one exception is anonymous read-only browsing
# (allow_unknown_age=True, POST /auth/device with neither age nor
# birth_date): a fresh device is created with age NULL so first
# launch can browse characters. It cannot send letters, earn
# points, or hold relationships (enforced by _is_registered in
# main.py); the 18+ gate applies when it registers an email
# account. minor_mode defaults to 1 for unknown age (protective
# default; is_adult stays None to signal "unknown").
# Old rows (birth_date NULL) are never re-gated: login / use of an
# already-registered account is unaffected by the new gate.

ADULT_AGE = 18

_BIRTH_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_birth_date(value: object) -> date:
    """Strict YYYY-MM-DD -> date. Raises ValueError (stable substrings,
    mapped to codes in errors.py) for a bad format or a future date."""
    if not isinstance(value, str) or not _BIRTH_DATE_RE.match(value):
        raise ValueError("birth_date must be YYYY-MM-DD")
    try:
        born = date.fromisoformat(value)
    except ValueError:
        raise ValueError("birth_date must be YYYY-MM-DD") from None
    if born > date.today():
        raise ValueError("birth_date must not be in the future")
    return born


def age_from_birth_date(born: date, on: date | None = None) -> int:
    """Whole years of age on `on` (default today): the birthday must
    have passed this year — not a plain year subtraction."""
    today = on or date.today()
    return today.year - born.year - (
        (today.month, today.day) < (born.month, born.day)
    )


def _is_adult(age: int | None, encrypted_birth_date: str | None) -> bool | None:
    """Already-adult flag for a stored row: from the (encrypted) birth
    date when one was collected, else from the stored age number;
    None only when neither is known."""
    if encrypted_birth_date:
        try:
            born = date.fromisoformat(decrypt_or_keep(encrypted_birth_date))
        except ValueError:
            pass
        else:
            return age_from_birth_date(born) >= ADULT_AGE
    if age is not None:
        return age >= ADULT_AGE
    return None


def device_exists(device_id: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM devices WHERE device_id = ?", (device_id,)
        ).fetchone()
        return row is not None


def get_device(device_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT device_id, age, minor_mode, plan, emergency_contact,"
            " birth_date, token_version, region_country, region_state,"
            " region_source, created_at"
            " FROM devices WHERE device_id = ?",
            (device_id,),
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    if d.get("emergency_contact"):
        d["emergency_contact"] = decrypt_or_keep(d["emergency_contact"])
    # Birth date is never exposed, not even decrypted: only the
    # "already adult" flag and whether one was ever collected.
    raw_birth_date = d.pop("birth_date", None)
    d["has_birth_date"] = bool(raw_birth_date)
    d["is_adult"] = _is_adult(d.get("age"), raw_birth_date)
    return d


def get_or_create_device(
    device_id: str, age: int | None = None, emergency_contact: str | None = None,
    birth_date: str | None = None, allow_unknown_age: bool = False,
) -> dict:
    """Create a device row.

    New devices register ONLY via `birth_date` (18+ gate, age
    derived from it). An `age` number without a birth date is
    refused for new devices (birth_date_required) — the legacy
    age-only path is closed. `allow_unknown_age` is ONLY for
    anonymous read-only browsing (neither age nor birth_date):
    the row is created with age NULL. Later calls for an existing
    device return the row untouched — old accounts are never
    re-gated. When both are given, birth_date wins."""
    existing = get_device(device_id)
    if existing:
        return existing
    encrypted_birth_date: str | None = None
    if birth_date is not None:
        born = parse_birth_date(birth_date)
        age = age_from_birth_date(born)
        if age < ADULT_AGE and not allow_unknown_age:
            raise ValueError(
                "users under 18 need to be 18 or older; registration refused"
            )
        if not 1 <= age <= 120:
            raise ValueError("age must be an integer between 1 and 120")
        minor_mode = 0 if age >= ADULT_AGE else 1
        encrypted_birth_date = encrypt_text(born.isoformat())
    elif age is not None:
        # Legacy age-only registration: closed for new devices.
        raise ValueError(
            "birth_date is required for new registration; "
            "age-only registration is no longer accepted"
        )
    elif allow_unknown_age:
        age = None
        minor_mode = 1  # protective default until 18+ is proven
    else:
        raise ValueError(
            "birth_date is required for new registration; "
            "age-only registration is no longer accepted"
        )
    with connect() as conn:
        # ON CONFLICT(device_id) DO NOTHING: concurrent first-time
        # registrations of the same device_id (app double-launch /
        # network retry hitting /auth/device twice) must be
        # idempotent — the loser returns the winner's row below
        # instead of a UNIQUE-constraint 500. Targeted conflict
        # handling (not OR IGNORE) so any OTHER constraint error
        # (future CHECK/UNIQUE/NOT NULL) still raises instead of
        # being silently swallowed as a fake idempotent success.
        # First writer wins for birth_date/age: later concurrent
        # callers get the winner's row untouched, same as the
        # existing-device early return above.
        conn.execute(
            "INSERT INTO devices (device_id, age, minor_mode, plan, emergency_contact,"
            " birth_date, token_version, created_at)"
            " VALUES (?, ?, ?, 'free', ?, ?, 0, ?)"
            " ON CONFLICT(device_id) DO NOTHING",
            (
                device_id, age, minor_mode,
                encrypt_text(emergency_contact) if emergency_contact else None,
                encrypted_birth_date,
                _today(),
            ),
        )
    return get_device(device_id)


def bump_token_version(device_id: str) -> int:
    """H1: revoke every token ever issued for this device. The next
    issue_token embeds the new version; verify_token rejects any
    token carrying the old version (401 token_revoked). Used by
    logout, user password change and password reset. Returns the new
    version (0 when the device does not exist)."""
    with connect() as conn:
        conn.execute(
            "UPDATE devices SET token_version = token_version + 1 WHERE device_id = ?",
            (device_id,),
        )
        row = conn.execute(
            "SELECT token_version FROM devices WHERE device_id = ?",
            (device_id,),
        ).fetchone()
    return row["token_version"] if row else 0


# ---- postmark region (P2: country + province/state, never city) ----

_REGION_COUNTRY_RE = re.compile(r"^[A-Za-z]{2}$")


def normalize_region(country, state) -> tuple[str | None, str | None]:
    """Validate a region pair. Country is ISO alpha-2 (stored upper);
    state/province is free text up to 64 chars. Empty means unset.
    Raises ValueError on a malformed country / overlong state."""
    c = str(country).strip().upper() if country else None
    if c == "":
        c = None
    if c is not None and not _REGION_COUNTRY_RE.match(c):
        raise ValueError("region_country must be an ISO alpha-2 code")
    st = str(state).strip() if state else None
    if st == "":
        st = None
    if st is not None and len(st) > 64:
        raise ValueError("region_state is too long (max 64 chars)")
    return c, st


def device_region(device_id: str) -> dict:
    """{region_country, region_state, region_source} for a device
    (all None when unset / unknown device)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT region_country, region_state, region_source"
            " FROM devices WHERE device_id = ?", (device_id,),
        ).fetchone()
    if not row:
        return {"region_country": None, "region_state": None,
                "region_source": None}
    return dict(row)


def set_device_region(device_id: str, country, state,
                      source: str = "user") -> dict:
    """Store the postmark region. A 'system' report (device locale)
    only fills while unset and never overwrites a user-set region;
    a 'user' setting (account page) always wins, including clearing
    both fields. The users row mirrors the value for the account."""
    c, st = normalize_region(country, state)
    current = device_region(device_id)
    if source == "system" and (
            current["region_source"] == "user"
            or current["region_country"] or current["region_state"]):
        return current
    with connect() as conn:
        conn.execute(
            "UPDATE devices SET region_country = ?, region_state = ?,"
            " region_source = ? WHERE device_id = ?",
            (c, st, source, device_id),
        )
        conn.execute(
            "UPDATE users SET region_country = ?, region_state = ?"
            " WHERE device_id = ?",
            (c, st, device_id),
        )
    return device_region(device_id)


def region_label(country, state) -> str:
    """Postmark place for the user side: province/state when known,
    else the country code, else "" (never an invented city)."""
    if state:
        return str(state)
    return str(country) if country else ""


def _sync_plan_cache_in_txn(conn, device_id: str, plan_resolver) -> str:
    """Mirror the subscription-derived tier into the devices.plan
    CACHE, inside the caller's open write transaction.

    The plan is recomputed by plan_resolver from subscription rows
    read on THIS connection — i.e. the state as of this transaction,
    including the write that triggered the sync — and written to
    devices.plan before commit. Subscription write + cache recompute
    + cache write are therefore atomic against other writers: a
    concurrent notification/verify cannot interleave between
    "compute tier" and "write cache" and leave a stale plan behind
    (the A9 cache race: old thread computes free, new thread writes
    premium, old thread writes free back).

    This is NOT an entitlement-granting path: entitlement is derived
    from the subscriptions table by billing.current_tier(), and this
    only mirrors that result for display / legacy readers. The
    resolver must be app.billing's own tier derivation, so no other
    code path can flip a device to a paid plan without a verified
    purchase.
    """
    if getattr(plan_resolver, "__module__", "") != "app.billing":
        raise PermissionError(
            "devices.plan may only be synced by app.billing after "
            "store verification; entitlement comes from subscriptions"
        )
    rows = conn.execute(
        "SELECT * FROM subscriptions WHERE device_id = ?"
        " ORDER BY updated_at DESC, id DESC",
        (device_id,),
    ).fetchall()
    plan = plan_resolver([_subscription_row(r) for r in rows])
    if plan not in ("free", "member", "premium"):
        raise ValueError(f"unknown plan: {plan}")
    conn.execute(
        "UPDATE devices SET plan = ? WHERE device_id = ?",
        (plan, device_id),
    )
    return plan


# ---- subscriptions (store billing) ----

SUBSCRIPTION_PLATFORMS = ("google", "apple")
SUBSCRIPTION_TIERS = ("member", "premium")
SUBSCRIPTION_STATUSES = (
    "active", "canceled", "expired", "grace", "on_hold", "refunded",
)


def _subscription_row(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["auto_renew"] = bool(d["auto_renew"])
    return d


_ENTITLED_STATUSES = ("active", "grace", "canceled")
# Renewal timing grace shared with the ticket coverage chain: a
# resubscribe within this window of the old expiry still counts as
# continuous coverage.
_COVERAGE_GRACE = timedelta(days=2)


def _period_started_at(existing, *, tier: str, status: str,
                       expires_at: str | None, now: str) -> str:
    """Start of the row's current continuous coverage segment.

    Kept across continuous renewals; reset to ``now`` when the same
    row comes back after a lapse (old expiry beyond the grace
    window, or an expired/refunded row becoming entitled again) so
    the archive-ticket coverage chain can see the gap that an
    in-place row update would otherwise hide. A tier change INTO
    member also resets it: premium time must not count as member
    coverage for ticket accrual. Legacy rows (NULL) backfill from
    created_at on their next continuous write.
    """
    prev_period = (dict(existing).get("period_started_at")
                   or existing["created_at"])
    if status not in _ENTITLED_STATUSES:
        return prev_period
    new_expires = _parse_dt(expires_at)
    now_dt = _parse_dt(now)
    if new_expires is None or now_dt is None or new_expires <= now_dt:
        return prev_period
    if tier == "member" and existing["tier"] != "member":
        return now
    # Expired/refunded rows get NO renewal grace (ChatGPT P2):
    # resubscribing within 48h of a refund/revocation/expiry is a
    # new segment, not continuous coverage. This check must come
    # BEFORE the expiry-grace branch below.
    if existing["status"] in ("expired", "refunded"):
        return now
    prev_expires = _parse_dt(existing["expires_at"])
    if prev_expires is not None:
        if prev_expires < now_dt - _COVERAGE_GRACE:
            return now
        return prev_period
    return prev_period


def upsert_subscription(
    *, device_id: str, platform: str, product_id: str, tier: str,
    purchase_token_hash: str | None, original_transaction_id: str | None,
    status: str, expires_at: str | None, auto_renew: bool,
    plan_resolver=None,
) -> dict:
    """Insert or update the subscription row for one store purchase.

    Identity is (platform, purchase_token_hash) for Google and
    (platform, original_transaction_id) for Apple. A purchase already
    bound to a DIFFERENT device is refused (ValueError
    "subscription bound to another device") — a leaked token / txn id
    must not move entitlement to another account; the anonymous ->
    email merge moves rows explicitly instead.
    """
    if platform not in SUBSCRIPTION_PLATFORMS:
        raise ValueError(f"unknown platform: {platform}")
    if tier not in SUBSCRIPTION_TIERS:
        raise ValueError(f"unknown tier: {tier}")
    if status not in SUBSCRIPTION_STATUSES:
        raise ValueError(f"unknown subscription status: {status}")
    now = _now_iso()
    with connect() as conn:
        # BEGIN IMMEDIATE takes the write lock before the
        # read-then-insert/update below, so two concurrent first
        # writes of the same purchase (e.g. verify + RTDN racing)
        # serialise instead of both reading "no row" and colliding
        # on the UNIQUE identity index. It also means the plan-cache
        # recompute at the end reads a state no other writer can
        # change mid-transaction.
        conn.execute("BEGIN IMMEDIATE")
        existing = None
        if purchase_token_hash:
            existing = conn.execute(
                "SELECT * FROM subscriptions"
                " WHERE platform = ? AND purchase_token_hash = ?",
                (platform, purchase_token_hash),
            ).fetchone()
        if existing is None and original_transaction_id:
            existing = conn.execute(
                "SELECT * FROM subscriptions"
                " WHERE platform = ? AND original_transaction_id = ?",
                (platform, original_transaction_id),
            ).fetchone()
        if existing is not None:
            if existing["device_id"] != device_id:
                raise ValueError("subscription bound to another device")
            conn.execute(
                "UPDATE subscriptions SET product_id = ?, tier = ?,"
                " purchase_token_hash = COALESCE(?, purchase_token_hash),"
                " original_transaction_id ="
                "   COALESCE(?, original_transaction_id),"
                " status = ?, expires_at = ?, period_started_at = ?,"
                " auto_renew = ?, updated_at = ? WHERE id = ?",
                (product_id, tier, purchase_token_hash,
                 original_transaction_id, status, expires_at,
                 _period_started_at(existing, tier=tier, status=status,
                                    expires_at=expires_at, now=now),
                 1 if auto_renew else 0, now, existing["id"]),
            )
            row_id = existing["id"]
        else:
            cur = conn.execute(
                "INSERT INTO subscriptions (device_id, platform,"
                " product_id, tier, purchase_token_hash,"
                " original_transaction_id, status, expires_at,"
                " period_started_at, auto_renew, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (device_id, platform, product_id, tier,
                 purchase_token_hash, original_transaction_id, status,
                 expires_at, now, 1 if auto_renew else 0, now, now),
            )
            row_id = cur.lastrowid
        row = conn.execute(
            "SELECT * FROM subscriptions WHERE id = ?", (row_id,),
        ).fetchone()
        if plan_resolver is not None:
            # Same transaction as the upsert: the devices.plan cache
            # is recomputed from in-transaction rows, never from a
            # tier computed outside the write (A9 cache race).
            _sync_plan_cache_in_txn(conn, device_id, plan_resolver)
    return _subscription_row(row)


def get_subscription_by_token_hash(platform: str, purchase_token_hash: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM subscriptions"
            " WHERE platform = ? AND purchase_token_hash = ?",
            (platform, purchase_token_hash),
        ).fetchone()
    return _subscription_row(row)


def get_subscription_by_original_transaction_id(
    platform: str, original_transaction_id: str,
) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM subscriptions"
            " WHERE platform = ? AND original_transaction_id = ?",
            (platform, original_transaction_id),
        ).fetchone()
    return _subscription_row(row)


def list_subscriptions(device_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM subscriptions WHERE device_id = ?"
            " ORDER BY updated_at DESC, id DESC",
            (device_id,),
        ).fetchall()
    return [_subscription_row(r) for r in rows]


def _period_started_case(fields: dict, now: str) -> tuple[str, list]:
    """SQL twin of _period_started_at for the partial-update paths,
    where the old row must be judged inside the UPDATE itself (the
    Apple CAS must not read-then-write). Effective new values fall
    back to the stored ones; timestamps compare lexicographically
    as ISO-8601, like the expires_at monotonic guard below."""
    entitled = ", ".join(f"'{s}'" for s in _ENTITLED_STATUSES)
    grace_floor = (_parse_dt(now) - _COVERAGE_GRACE).isoformat()
    sql = (
        "period_started_at = CASE"
        f" WHEN COALESCE(?, status) NOT IN ({entitled})"
        "   THEN COALESCE(period_started_at, created_at)"
        " WHEN COALESCE(?, expires_at) IS NULL"
        "   OR COALESCE(?, expires_at) <= ?"
        "   THEN COALESCE(period_started_at, created_at)"
        " WHEN COALESCE(?, tier) = 'member' AND tier != 'member'"
        "   THEN ?"
        # Expired/refunded first: no 2d renewal grace (Python twin).
        " WHEN status IN ('expired', 'refunded') THEN ?"
        " WHEN expires_at IS NOT NULL AND expires_at < ? THEN ?"
        " ELSE COALESCE(period_started_at, created_at) END")
    params = [fields.get("status"), fields.get("expires_at"),
              fields.get("expires_at"), now, fields.get("tier"), now,
              now, grace_floor, now]
    return sql, params


def _validate_subscription_update(fields: dict) -> None:
    allowed = {"status", "expires_at", "auto_renew", "product_id", "tier",
               "last_notification_uuid", "last_notification_signed_date"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"subscription fields not updatable: {sorted(unknown)}")
    if "status" in fields and fields["status"] not in SUBSCRIPTION_STATUSES:
        raise ValueError(f"unknown subscription status: {fields['status']}")
    if "tier" in fields and fields["tier"] not in SUBSCRIPTION_TIERS:
        raise ValueError(f"unknown tier: {fields['tier']}")


def update_subscription(subscription_id: int, **fields) -> dict | None:
    """Partial update from a store notification (RTDN / Apple Server
    Notifications). Only status / expires_at / auto_renew /
    product_id / tier and the Apple notification idempotency fields
    may change; identity fields never do."""
    _validate_subscription_update(fields)
    if not fields:
        with connect() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE id = ?",
                (subscription_id,),
            ).fetchone()
        return _subscription_row(row)
    sets = []
    values = []
    for key, value in fields.items():
        sets.append(f"{key} = ?")
        values.append((1 if value else 0) if key == "auto_renew" else value)
    now = _now_iso()
    period_sql, period_params = _period_started_case(fields, now)
    sets.append(period_sql)
    values.extend(period_params)
    sets.append("updated_at = ?")
    values.append(now)
    values.append(subscription_id)
    with connect() as conn:
        conn.execute(
            f"UPDATE subscriptions SET {', '.join(sets)} WHERE id = ?",
            values,
        )
        row = conn.execute(
            "SELECT * FROM subscriptions WHERE id = ?", (subscription_id,),
        ).fetchone()
    return _subscription_row(row)


def update_subscription_if_newer_notification(
    subscription_id: int, signed_date: int, plan_resolver=None,
    **fields,
) -> dict | None:
    """Atomic compare-and-set apply of an Apple Server Notification.

    The ordering check lives in the UPDATE's WHERE clause, not in a
    Python read-then-judge: the row is updated only when no
    notification has been applied yet or this one's signedDate is
    STRICTLY greater than the last applied signedDate. An equal
    signedDate (same UUID redelivery, or a different UUID signed in
    the same millisecond) never applies — first writer wins, the
    rest are stale/duplicate. Two concurrent notifications therefore
    cannot interleave read/check/write: whichever UPDATE lands second
    re-evaluates the WHERE against the winner's signedDate, so an
    older EXPIRED can never overwrite a newer DID_RENEW.

    fields must carry last_notification_uuid and
    last_notification_signed_date == signed_date, so the UUID record
    and the state change commit in the same statement/transaction.

    expires_at monotonic guard, also in SQL (the Python-side check it
    replaces read a possibly-stale row): expires_at never moves
    backwards, except refunded/revoked which legitimately end
    entitlement now. expires_at values are UTC ISO-8601 strings, so
    lexicographic comparison is chronological.

    When plan_resolver is given and the CAS applies, the
    devices.plan cache is recomputed from in-transaction rows and
    written in the SAME transaction (see _sync_plan_cache_in_txn);
    a stale/duplicate notification (rowcount 0) touches neither the
    subscription nor the cache.

    Returns the updated row, or None when no row matched (stale or
    duplicate — caller must not change state/entitlement)."""
    _validate_subscription_update(fields)
    if fields.get("last_notification_signed_date") != signed_date:
        raise ValueError(
            "last_notification_signed_date must equal signed_date")
    if not fields.get("last_notification_uuid"):
        raise ValueError("last_notification_uuid is required")
    sets = []
    values = []
    for key, value in fields.items():
        if key == "expires_at":
            sets.append(
                "expires_at = CASE"
                " WHEN ? IN ('refunded', 'revoked') THEN ?"
                " WHEN expires_at IS NULL THEN ?"
                " WHEN ? >= expires_at THEN ?"
                " ELSE expires_at END")
            values.extend([fields.get("status"), value, value,
                           value, value])
        else:
            sets.append(f"{key} = ?")
            values.append(
                (1 if value else 0) if key == "auto_renew" else value)
    now = _now_iso()
    period_sql, period_params = _period_started_case(fields, now)
    sets.append(period_sql)
    values.extend(period_params)
    sets.append("updated_at = ?")
    values.append(now)
    values.extend([subscription_id, signed_date])
    with connect() as conn:
        cur = conn.execute(
            f"UPDATE subscriptions SET {', '.join(sets)}"
            " WHERE id = ?"
            " AND (last_notification_signed_date IS NULL"
            "      OR last_notification_signed_date < ?)",
            values,
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute(
            "SELECT * FROM subscriptions WHERE id = ?", (subscription_id,),
        ).fetchone()
        if plan_resolver is not None:
            _sync_plan_cache_in_txn(
                conn, row["device_id"], plan_resolver)
    return _subscription_row(row)


# ---- characters ----

def _decode_character(row: dict) -> dict:
    row["hobbies"] = json.loads(row.get("hobbies") or "[]")
    try:
        row["region_weights"] = json.loads(row.get("region_weights") or "{}")
    except (ValueError, TypeError):
        row["region_weights"] = {}
    row["topics"] = json.loads(row.get("topics") or "[]")
    try:
        photos = json.loads(row.get("photos") or "")
    except (ValueError, TypeError):
        photos = None
    if not isinstance(photos, list) or not photos:
        photos = placeholder_photos()
    try:
        candid = json.loads(row.get("candid_photos") or "")
    except (ValueError, TypeError):
        candid = None
    if not isinstance(candid, list):
        candid = []
    seed = BY_ID.get(row.get("id") or "")
    # English seed fields live in characters.py (not DB columns): the
    # seed is their source of truth, attached on every read.
    for field, value in EN_FIELDS.get(row.get("id") or "", {}).items():
        if not row.get(field):
            row[field] = value
    row["listing_status"] = row.get("listing_status") or "ready"
    if seed and not row.get("interaction_personality"):
        row["interaction_personality"] = seed.get("interaction_personality")
    if seed:
        for field in ("work_content", "visual_color"):
            if not row.get(field):
                row[field] = seed.get(field)
        if not row.get("region_weights"):
            row["region_weights"] = seed.get("region_weights") or {}
    if seed:
        # Rows seeded before the photos went live still carry
        # placeholders (photo_url NULL / status "pending"): prefer the
        # seed's real photos so an already-deployed DB heals on read,
        # even if the backfill in _seed_characters was skipped.
        if all(
            isinstance(p, dict) and p.get("is_placeholder")
            for p in photos
        ):
            photos = seed.get("photos") or photos
            row["photo_url"] = seed.get("photo_url") or row.get("photo_url")
            row["photo_status"] = seed.get("photo_status") or row.get("photo_status")
        if not candid:
            candid = seed.get("candid_photos") or []
    row["photos"] = photos
    row["candid_photos"] = candid
    row["unlocked_by_default"] = bool(row.get("unlocked_by_default"))
    seed_ai = bool((seed or {}).get("is_ai_persona"))
    row["is_ai_persona"] = bool(row.get("is_ai_persona")) or seed_ai
    row["is_ai"] = True
    row["ai_label"] = ("AI 数字知己" if row.get("id") == "AI01"
                       else "AI 生成 · 虚拟人物")
    row["relationship"] = row.get("relationship") or "知己"
    return row


def list_characters(include_draft: bool = False) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM characters ORDER BY id").fetchall()
    chars = [_decode_character(dict(r)) for r in rows]
    if not include_draft:
        # Draft characters are admin work-in-progress: never public.
        chars = [c for c in chars if c.get("listing_status") != "draft"]
    return chars


def get_character(character_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM characters WHERE id = ?", (character_id,)
        ).fetchone()
    return _decode_character(dict(row)) if row else None


def update_character_interaction_personality(
        character_id: str, text: str) -> dict | None:
    """Admin edit of the long-term interaction constraint. Empty text
    clears the override; _decode_character then falls back to seed."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE characters SET interaction_personality = ? WHERE id = ?",
            (text.strip() or None, character_id))
        if cur.rowcount == 0:
            return None
    return get_character(character_id)




# Admin character entry (人物库): new pen pals are created as drafts
# and only become public / listable in an issue once an admin marks
# them ready (publish validation then re-checks bilingual fields and
# photo_status). Photo files themselves still ship with the image /
# DATA_DIR pipeline — photo_status is the gate, not an upload here.
CHARACTER_EDITABLE_FIELDS = (
    "name", "name_en", "age", "gender", "occupation", "occupation_en",
    "city", "city_en", "motto", "motto_en", "personality",
    "personality_en", "writing_style", "writing_style_en",
    "interaction_personality", "boundaries", "boundaries_en",
    "life_history", "life_history_en", "photo_url", "photo_status",
    "listing_status",
)


def create_character(fields: dict) -> dict:
    cid = str(fields.get("id") or "").strip().upper()
    problems = []
    if not re.fullmatch(r"[A-Z]{2}\d{2}", cid):
        problems.append("id must look like US07 (2 letters + 2 digits)")
    for field in ("name", "gender", "occupation", "personality",
                  "writing_style", "boundaries", "life_history"):
        if not str(fields.get(field) or "").strip():
            problems.append(f"{field} is required")
    listing = fields.get("listing_status") or "draft"
    if listing not in CHARACTER_LISTING_STATUSES:
        problems.append(
            f"listing_status must be one of {CHARACTER_LISTING_STATUSES}")
    photo_status = fields.get("photo_status") or "pending"
    if photo_status not in ("pending", "ready"):
        problems.append("photo_status must be pending or ready")
    if problems:
        raise IssueValidationError(problems)
    hobbies = fields.get("hobbies") or []
    topics = fields.get("topics") or []
    with connect() as conn:
        if conn.execute("SELECT 1 FROM characters WHERE id = ?",
                        (cid,)).fetchone():
            raise IssueValidationError([f"character {cid} already exists"])
        conn.execute(
            "INSERT INTO characters (id, name, name_en, age, gender,"
            " occupation, occupation_en, appearance, personality,"
            " personality_en, hobbies, writing_style, writing_style_en,"
            " interaction_personality, topics, boundaries,"
            " boundaries_en, life_history, life_history_en, photo_prompt,"
            " photo_url, photo_status, city, city_en, motto, motto_en,"
            " photos, candid_photos, relationship, unlocked_by_default,"
            " is_ai_persona, listing_status)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
            "?,?,?,?,?,?,?)",
            (cid, fields["name"].strip(),
             (fields.get("name_en") or "").strip() or None,
             fields.get("age"), fields["gender"].strip(),
             fields["occupation"].strip(),
             (fields.get("occupation_en") or "").strip() or None,
             (fields.get("appearance") or "AI 生成人物照（定版），虚拟人物。"),
             fields["personality"].strip(),
             (fields.get("personality_en") or "").strip() or None,
             json.dumps(hobbies, ensure_ascii=False),
             fields["writing_style"].strip(),
             (fields.get("writing_style_en") or "").strip() or None,
             (fields.get("interaction_personality") or "").strip() or None,
             json.dumps(topics, ensure_ascii=False),
             fields["boundaries"].strip(),
             (fields.get("boundaries_en") or "").strip() or None,
             fields["life_history"].strip(),
             (fields.get("life_history_en") or "").strip() or None,
             (fields.get("photo_prompt") or "admin-created"),
             (fields.get("photo_url") or "").strip() or None,
             photo_status,
             (fields.get("city") or "").strip() or None,
             (fields.get("city_en") or "").strip() or None,
             (fields.get("motto") or "").strip() or None,
             (fields.get("motto_en") or "").strip() or None,
             json.dumps(placeholder_photos(), ensure_ascii=False),
             "[]", "知己", 0, 0, listing))
    return get_character(cid)


def update_character_fields(character_id: str,
                            fields: dict) -> dict | None:
    updates = {k: v for k, v in fields.items()
               if k in CHARACTER_EDITABLE_FIELDS and v is not None}
    if "listing_status" in updates and \
            updates["listing_status"] not in CHARACTER_LISTING_STATUSES:
        raise IssueValidationError(
            [f"listing_status must be one of "
             f"{CHARACTER_LISTING_STATUSES}"])
    if "photo_status" in updates and \
            updates["photo_status"] not in ("pending", "ready"):
        raise IssueValidationError(
            ["photo_status must be pending or ready"])
    if not updates:
        return get_character(character_id)
    sets = ", ".join(f"{k} = ?" for k in updates)
    with connect() as conn:
        cur = conn.execute(
            f"UPDATE characters SET {sets} WHERE id = ?",
            (*updates.values(), character_id))
        if cur.rowcount == 0:
            return None
    return get_character(character_id)

# ---- monthly issues (月度征友启事) ----
#
# One unified issue for every user (no per-user first issue). Three
# things stay separate (第二家评审): contacts = letters actually
# written (communicated, permanent), access = subscription tier
# (premium reads the full archive), tickets = unlocks rows earned by
# points / referrals (permanent) or member/premium choice (re-locks
# after expiry unless communicated — see unlocked_character_ids).
# An issue only adds a time window in which anyone may write a first
# letter to a listed pen pal; it never removes a contact, a ticket,
# or a subscription right.
#
# Clock: server-unified Asia/Shanghai (fixed UTC+8, no DST). The
# client clock is never consulted for current/grace/archive.

ISSUE_TZ = timezone(timedelta(hours=8))
ISSUE_GRACE_DAYS = 7
ISSUE_MIN_CHARACTERS = 10
ISSUE_MAX_CHARACTERS = 12
ISSUE_RESIDENT_ID = "AI01"  # Ari is resident in every issue
ISSUE_MAX_PER_YEAR = 3
ISSUE_MIN_GAP_ISSUES = 2  # republish: skip at least 2 issues
CHARACTER_LISTING_STATUSES = ("draft", "ready", "retired")


class IssueValidationError(ValueError):
    """Publish/CRUD validation failure with every problem listed, so
    the admin sees the whole checklist at once, not one drip at a
    time."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def issue_now() -> datetime:
    return datetime.now(ISSUE_TZ)


def _parse_issue_dt(value) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ISSUE_TZ)
    return dt.astimezone(ISSUE_TZ)


def _month_window(year: int, month: int) -> tuple[datetime, datetime]:
    starts = datetime(year, month, 1, tzinfo=ISSUE_TZ)
    ends = (datetime(year + 1, 1, 1, tzinfo=ISSUE_TZ) if month == 12
            else datetime(year, month + 1, 1, tzinfo=ISSUE_TZ))
    return starts, ends


def _issue_dict(row: dict, roster: list[dict]) -> dict:
    return {
        "id": row["id"],
        "issue_key": row["issue_key"],
        "title": row["title"],
        "status": row["status"],
        "starts_at": row["starts_at"],
        "ends_at": row["ends_at"],
        "grace_until": row["grace_until"],
        "grace_days": ISSUE_GRACE_DAYS,
        "is_inaugural": bool(row.get("is_inaugural")),
        "published_at": row.get("published_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "character_ids": [r["character_id"] for r in roster],
        "characters": [
            {"character_id": r["character_id"],
             "sort_order": r["sort_order"],
             "is_new": bool(r["is_new"]),
             "is_carryover": bool(r.get("is_carryover")),
             "is_resident": r["character_id"] == ISSUE_RESIDENT_ID}
            for r in roster
        ],
        "character_count": len(roster),
    }


def _issue_roster(conn, issue_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT character_id, sort_order, is_new, is_carryover"
        " FROM issue_characters"
        " WHERE issue_id = ? ORDER BY sort_order, character_id",
        (issue_id,)).fetchall()]


def list_issues() -> list[dict]:
    with connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM issues ORDER BY starts_at, id").fetchall()]
        return [_issue_dict(r, _issue_roster(conn, r["id"])) for r in rows]


def get_issue(issue_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        if row is None:
            return None
        return _issue_dict(dict(row), _issue_roster(conn, issue_id))


def issue_phase(issue: dict, now: datetime | None = None) -> str:
    """draft / future / current / grace / archive, from the server
    clock only. Grace is the 7 days after ends_at (补寄期): the
    previous issue's pen pals can still be written to for a first
    letter, then they become archive."""
    if issue.get("status") != "published":
        return "draft"
    now = _parse_issue_dt(now) or issue_now()
    starts = _parse_issue_dt(issue["starts_at"])
    ends = _parse_issue_dt(issue["ends_at"])
    grace = _parse_issue_dt(issue["grace_until"])
    if now < starts:
        return "future"
    if now < ends:
        return "current"
    if grace is not None and now < grace:
        return "grace"
    return "archive"


def _normalise_roster(character_ids, new_ids=None,
                      carryover_ids=None) -> list[dict]:
    new_set = set(new_ids or [])
    carry_set = set(carryover_ids or [])
    roster, seen = [], set()
    for i, cid in enumerate(character_ids or []):
        cid = str(cid).strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        roster.append({"character_id": cid, "sort_order": i,
                       "is_new": cid in new_set,
                       "is_carryover": cid in carry_set})
    return roster


def _validate_issue_shape(issue_key: str, starts, ends,
                          roster: list[dict]) -> list[str]:
    problems = []
    if not re.fullmatch(r"\d{4}-\d{2}", issue_key or ""):
        problems.append("issue_key must be YYYY-MM")
        return problems
    year, month = int(issue_key[:4]), int(issue_key[5:7])
    if not 1 <= month <= 12:
        problems.append("issue_key month must be 01-12")
        return problems
    want_starts, want_ends = _month_window(year, month)
    if starts is None or ends is None:
        problems.append("starts_at/ends_at must be ISO datetimes")
    else:
        if starts != want_starts:
            problems.append(
                f"starts_at must be {want_starts.isoformat()} "
                "(1st of the issue month, Asia/Shanghai)")
        if ends != want_ends:
            problems.append(
                f"ends_at must be {want_ends.isoformat()} "
                "(1st of the next month, Asia/Shanghai)")
    ids = [r["character_id"] for r in roster]
    if len(ids) != len(set(ids)):
        problems.append("character_ids contains duplicates")
    return problems


def create_issue(issue_key: str, title: str, starts_at, ends_at,
                 character_ids, new_character_ids=None,
                 carryover_character_ids=None) -> dict:
    starts, ends = _parse_issue_dt(starts_at), _parse_issue_dt(ends_at)
    roster = _normalise_roster(character_ids, new_character_ids,
                               carryover_character_ids)
    problems = _validate_issue_shape(issue_key, starts, ends, roster)
    if not (title or "").strip():
        problems.append("title is required")
    with connect() as conn:
        known = {r[0] for r in conn.execute("SELECT id FROM characters")}
        unknown = [r["character_id"] for r in roster
                   if r["character_id"] not in known]
        if unknown:
            problems.append(f"unknown character_ids: {', '.join(unknown)}")
        if conn.execute("SELECT 1 FROM issues WHERE issue_key = ?",
                        (issue_key,)).fetchone():
            problems.append(f"issue {issue_key} already exists")
        if problems:
            raise IssueValidationError(problems)
        now = _now_iso()
        cur = conn.execute(
            "INSERT OR IGNORE INTO issues (issue_key, title, status, starts_at,"
            " ends_at, grace_until, is_inaugural, created_at, updated_at)"
            " VALUES (?, ?, 'draft', ?, ?, ?, 0, ?, ?)",
            (issue_key, title.strip(), starts.isoformat(),
             ends.isoformat(),
             (ends + timedelta(days=ISSUE_GRACE_DAYS)).isoformat(),
             now, now))
        if cur.rowcount == 0:
            # Concurrent create of the same month won the race;
            # lastrowid is meaningless here and must not seed
            # issue_characters rows (review P2).
            raise IssueValidationError(
                [f"issue {issue_key} already exists"])
        issue_id = cur.lastrowid
        for r in roster:
            conn.execute(
                "INSERT INTO issue_characters"
                " (issue_id, character_id, sort_order, is_new,"
                " is_carryover) VALUES (?, ?, ?, ?, ?)",
                (issue_id, r["character_id"], r["sort_order"],
                 1 if r["is_new"] else 0,
                 1 if r.get("is_carryover") else 0))
    return get_issue(issue_id)


def _immediate_conn():
    """Connection holding the SQLite write lock (BEGIN IMMEDIATE):
    status re-check + validation + write are atomic vs other
    writers, closing the publish/edit/delete TOCTOU (review P2).
    Caller must COMMIT/ROLLBACK and close."""
    conn = connect()
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    return conn


def _get_issue_conn(conn, issue_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
    if row is None:
        return None
    return _issue_dict(dict(row), _issue_roster(conn, issue_id))


def update_issue(issue_id: int, title=None, character_ids=None,
                 new_character_ids=None,
                 carryover_character_ids=None) -> dict | None:
    """Drafts are freely editable. A published issue's roster and
    window are history — only its title may change. Status is
    re-read inside the write transaction (TOCTOU-safe)."""
    conn = _immediate_conn()
    try:
        issue = _get_issue_conn(conn, issue_id)
        if issue is None:
            conn.execute("ROLLBACK")
            return None
        if issue["status"] == "published" and character_ids is not None:
            raise IssueValidationError(
                ["a published issue's roster cannot be changed; "
                 "create the next issue instead"])
        if title is not None:
            if not title.strip():
                raise IssueValidationError(["title is required"])
            conn.execute(
                "UPDATE issues SET title = ?, updated_at = ? WHERE id = ?",
                (title.strip(), _now_iso(), issue_id))
        if character_ids is not None:
            roster = _normalise_roster(
                character_ids, new_character_ids,
                carryover_character_ids)
            known = {r[0] for r in conn.execute("SELECT id FROM characters")}
            unknown = [r["character_id"] for r in roster
                       if r["character_id"] not in known]
            if unknown:
                raise IssueValidationError(
                    [f"unknown character_ids: {', '.join(unknown)}"])
            conn.execute("DELETE FROM issue_characters WHERE issue_id = ?",
                         (issue_id,))
            for r in roster:
                conn.execute(
                    "INSERT INTO issue_characters"
                    " (issue_id, character_id, sort_order, is_new,"
                    " is_carryover) VALUES (?, ?, ?, ?, ?)",
                    (issue_id, r["character_id"], r["sort_order"],
                     1 if r["is_new"] else 0,
                     1 if r.get("is_carryover") else 0))
            conn.execute(
                "UPDATE issues SET updated_at = ? WHERE id = ?",
                (_now_iso(), issue_id))
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    return get_issue(issue_id)

def delete_issue(issue_id: int) -> bool:
    """Only drafts can be deleted; published history is kept.
    Status re-read inside the write transaction."""
    conn = _immediate_conn()
    try:
        issue = _get_issue_conn(conn, issue_id)
        if issue is None:
            conn.execute("ROLLBACK")
            return False
        if issue["status"] == "published":
            raise IssueValidationError(
                ["a published issue cannot be deleted"])
        conn.execute("DELETE FROM issue_characters WHERE issue_id = ?",
                     (issue_id,))
        conn.execute("DELETE FROM issues WHERE id = ?", (issue_id,))
        conn.execute("COMMIT")
        return True
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

def validate_issue_publish(issue: dict) -> tuple[list[str], list[str]]:
    """(problems, warnings) for publishing. Problems block; warnings
    (region crowding, gender imbalance) are advice for the editor.
    The inaugural issue is exempt from the 10-12 cap and from
    republish history — it lists the whole cast once, and counting
    it would block every pen pal from the next two issues."""
    problems: list[str] = []
    warnings: list[str] = []
    starts = _parse_issue_dt(issue["starts_at"])
    ends = _parse_issue_dt(issue["ends_at"])
    roster = issue["characters"]
    problems += _validate_issue_shape(
        issue["issue_key"], starts, ends,
        [{"character_id": r["character_id"]} for r in roster])
    ids = issue["character_ids"]
    if issue["is_inaugural"]:
        if len(ids) < ISSUE_MIN_CHARACTERS:
            problems.append("inaugural issue must list the full cast")
    elif not ISSUE_MIN_CHARACTERS <= len(ids) <= ISSUE_MAX_CHARACTERS:
        problems.append(
            f"an issue lists {ISSUE_MIN_CHARACTERS}-"
            f"{ISSUE_MAX_CHARACTERS} pen pals (this one has {len(ids)})")
    if ISSUE_RESIDENT_ID not in ids:
        problems.append(
            f"{ISSUE_RESIDENT_ID} (Ari) is resident and must be in "
            "every issue")
    chars = {}
    for cid in ids:
        char = get_character(cid)
        if char is None:
            problems.append(f"{cid}: character not found")
            continue
        chars[cid] = char
        if (char.get("listing_status") or "ready") != "ready":
            problems.append(
                f"{cid}: listing_status is "
                f"{char.get('listing_status')}, must be ready")
        if char.get("photo_status") != "ready":
            problems.append(f"{cid}: photo_status must be ready")
        for field in ("name", "occupation", "city", "motto",
                      "personality", "writing_style", "boundaries",
                      "life_history"):
            if not str(char.get(field) or "").strip():
                problems.append(f"{cid}: {field} is empty")
        for field in ("name_en", "occupation_en", "city_en",
                      "motto_en", "personality_en", "writing_style_en",
                      "boundaries_en", "life_history_en"):
            # Seed characters carry name/motto only in the original
            # (names are already romanised for most); those two are
            # required only for admin-created characters. The other
            # six EN fields exist for every seed character.
            if field in ("name_en", "motto_en") and cid in BY_ID:
                continue
            if not str(char.get(field) or "").strip():
                problems.append(f"{cid}: {field} is empty")
    others = [i for i in list_issues()
              if i["id"] != issue["id"] and i["status"] == "published"]
    for other in others:
        o_starts = _parse_issue_dt(other["starts_at"])
        o_ends = _parse_issue_dt(other["ends_at"])
        if starts and ends and starts < o_ends and ends > o_starts:
            problems.append(
                f"window overlaps published issue {other['issue_key']}")
    if not issue["is_inaugural"]:
        prev = [i for i in others
                if i["starts_at"] < issue["starts_at"]]
        prev_ids = set(prev[-1]["character_ids"]) if prev else set()
        for r in roster:
            if r.get("is_carryover") and \
                    r["character_id"] not in prev_ids:
                problems.append(
                    f"{r['character_id']}: marked carry-over but was "
                    "not in the previous published issue")
        # Republish rules (复刊): at most 3 issues per calendar year
        # and at least 2 issues between appearances, Ari exempt.
        history = sorted(
            (i for i in others if not i["is_inaugural"]),
            key=lambda i: i["starts_at"])
        before = [i for i in history if i["starts_at"] < issue["starts_at"]]
        after = [i for i in history if i["starts_at"] > issue["starts_at"]]
        neighbours = before[-ISSUE_MIN_GAP_ISSUES:] + \
            after[:ISSUE_MIN_GAP_ISSUES]
        year = issue["issue_key"][:4]
        for cid in ids:
            if cid == ISSUE_RESIDENT_ID:
                continue
            same_year = [i for i in history
                         if i["issue_key"][:4] == year
                         and cid in i["character_ids"]]
            if len(same_year) >= ISSUE_MAX_PER_YEAR:
                problems.append(
                    f"{cid}: already listed {len(same_year)} times in "
                    f"{year} (max {ISSUE_MAX_PER_YEAR} per year)")
            carryover = {r["character_id"] for r in roster
                         if r.get("is_carryover")}
            # Carry-over chain: the contiguous run of listings
            # ending at the immediately previous issue. The editor
            # explicitly carrying this pen pal over again makes the
            # whole run (origin included) intentional consecutive
            # listings, not a republish-gap violation — otherwise
            # the origin issue would block the 3rd consecutive
            # month. A run in following issues is exempt only when
            # its first entry is itself marked carry-over (it was
            # carried from this issue). Year cap still applies, so
            # a same-year chain stops at 3.
            before_chain = set()
            for i in reversed(before):
                if cid not in i["character_ids"]:
                    break
                before_chain.add(i["issue_key"])
            after_chain = set()
            for i in after:
                if cid not in i["character_ids"]:
                    break
                after_chain.add(i["issue_key"])
            after_carry = bool(after and after[0]["issue_key"]
                               in after_chain and any(
                                   r.get("is_carryover")
                                   for r in after[0]["characters"]
                                   if r["character_id"] == cid))
            clash = []
            for i in neighbours:
                if cid not in i["character_ids"]:
                    continue
                if cid in carryover and \
                        i["issue_key"] in before_chain:
                    continue
                if after_carry and i["issue_key"] in after_chain:
                    continue
                clash.append(i["issue_key"])
            if clash:
                problems.append(
                    f"{cid}: listed in {', '.join(clash)}; republish "
                    f"needs a gap of at least {ISSUE_MIN_GAP_ISSUES} "
                    "issues")
    regions: dict[str, int] = {}
    genders: dict[str, int] = {}
    for cid, char in chars.items():
        if cid == ISSUE_RESIDENT_ID:
            continue
        region = re.match(r"[A-Z]+", cid)
        if region:
            regions[region.group(0)] = regions.get(region.group(0), 0) + 1
        g = char.get("gender") or ""
        if g:
            genders[g] = genders.get(g, 0) + 1
    for region, n in sorted(regions.items()):
        if n > 3:
            warnings.append(f"region {region} has {n} pen pals (>3)")
    if len(genders) >= 2:
        counts = sorted(genders.values())
        if counts[-1] - counts[0] > 4:
            warnings.append(f"gender balance is uneven: {genders}")
    return problems, warnings


def issue_eligibility(issue_key: str) -> dict:
    """Editor picker data for a target month: every character with
    category carryover (in previous published issue) / refeature
    (past, gap+year rules pass) / new (never published) / blocked
    with reasons. Mirrors validate_issue_publish republish rules."""
    year = (issue_key or "")[:4]
    starts = None
    if re.fullmatch(r"\d{4}-\d{2}", issue_key or ""):
        starts, _ = _month_window(int(year), int(issue_key[5:7]))
    published = [i for i in list_issues() if i["status"] == "published"
                 and (starts is None
                      or i["starts_at"] < starts.isoformat())]
    prev = published[-1] if published else None
    prev_ids = set(prev["character_ids"]) if prev else set()
    history = [i for i in published if not i["is_inaugural"]]
    neighbours = history[-ISSUE_MIN_GAP_ISSUES:]
    out = []
    for char in list_characters(include_draft=True):
        cid = char["id"]
        appearances = [i for i in published
                       if cid in i["character_ids"]]
        last = appearances[-1]["issue_key"] if appearances else None
        year_count = len([i for i in history
                          if i["issue_key"][:4] == year
                          and cid in i["character_ids"]])
        reasons = []
        if (char.get("listing_status") or "ready") != "ready":
            reasons.append(f"listing_status={char.get('listing_status')}")
        if char.get("photo_status") != "ready":
            reasons.append("photo not ready")
        carryover = cid in prev_ids and cid != ISSUE_RESIDENT_ID
        if cid != ISSUE_RESIDENT_ID:
            if year_count >= ISSUE_MAX_PER_YEAR:
                reasons.append(
                    f"already {year_count} issues in {year} "
                    f"(max {ISSUE_MAX_PER_YEAR})")
            # Whole contiguous carry-over chain ending at prev is
            # exempt (origin included), mirroring validate: the
            # 3rd consecutive month must stay carry-eligible.
            chain = set()
            if carryover:
                for i in reversed(history):
                    if cid not in i["character_ids"]:
                        break
                    chain.add(i["issue_key"])
            clash = [i["issue_key"] for i in neighbours
                     if cid in i["character_ids"]
                     and i["issue_key"] not in chain]
            if clash:
                reasons.append(
                    f"listed in {', '.join(clash)}; needs "
                    f"{ISSUE_MIN_GAP_ISSUES}-issue gap")
        if cid == ISSUE_RESIDENT_ID:
            category = "resident"
        elif carryover:
            category = "carryover"
        elif not appearances:
            category = "new"
        else:
            category = "refeature"
        out.append({
            "id": cid, "name": char["name"],
            "listing_status": char.get("listing_status") or "ready",
            "photo_status": char.get("photo_status"),
            "category": category, "eligible": not reasons,
            "reasons": reasons, "last_issue_key": last,
            "appearances_this_year": year_count,
            "carryover_eligible": bool(carryover and not reasons),
        })
    return {"issue_key": issue_key,
            "previous_issue_key": prev["issue_key"] if prev else None,
            "characters": out}


def publish_issue(issue_id: int) -> dict | None:
    """Validate + publish atomically: the write lock is held from
    re-reading the issue through validation (which reads other
    issues/characters on separate connections — no other writer
    can change them meanwhile) to the status update."""
    conn = _immediate_conn()
    try:
        issue = _get_issue_conn(conn, issue_id)
        if issue is None:
            conn.execute("ROLLBACK")
            return None
        if issue["status"] == "published":
            conn.execute("ROLLBACK")
            return {**issue, "warnings": []}
        problems, warnings = validate_issue_publish(issue)
        if problems:
            raise IssueValidationError(problems)
        ends = _parse_issue_dt(issue["ends_at"])
        conn.execute(
            "UPDATE issues SET status = 'published', published_at = ?,"
            " grace_until = ?, updated_at = ? WHERE id = ?",
            (_now_iso(),
             (ends + timedelta(days=ISSUE_GRACE_DAYS)).isoformat(),
             _now_iso(), issue_id))
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    return {**get_issue(issue_id), "warnings": warnings}

def _seed_inaugural_issue(now: datetime | None = None) -> None:
    """First boot with the monthly-issue feature: the current month
    is the inaugural issue listing the whole ready cast (创刊号 21
    人全刊登), so nobody loses access on upgrade day. Runs only when
    no issue exists at all — later months are the admin's job, and a
    missing next issue simply means current=None (contacts/tickets
    still work), never a silently invented roster."""
    with connect() as conn:
        if conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0]:
            return
        roster = [r[0] for r in conn.execute(
            "SELECT id FROM characters"
            " WHERE COALESCE(listing_status, 'ready') = 'ready'"
            " ORDER BY id")]
        # Keep seed dossier order (Ari last) when the cast is the seed.
        order = {c["id"]: i for i, c in enumerate(CHARACTERS)}
        roster.sort(key=lambda cid: order.get(cid, 999))
        if not roster:
            return
        now = _parse_issue_dt(now) or issue_now()
        starts, ends = _month_window(now.year, now.month)
        issue_key = f"{now.year:04d}-{now.month:02d}"
        title = f"创刊号 · {now.year}年{now.month}月号"
        ts = _now_iso()
        cur = conn.execute(
            "INSERT OR IGNORE INTO issues (issue_key, title, status, starts_at,"
            " ends_at, grace_until, is_inaugural, published_at,"
            " created_at, updated_at)"
            " VALUES (?, ?, 'published', ?, ?, ?, 1, ?, ?, ?)",
            (issue_key, title, starts.isoformat(), ends.isoformat(),
             (ends + timedelta(days=ISSUE_GRACE_DAYS)).isoformat(),
             ts, ts, ts))
        if cur.rowcount == 0:
            return  # a concurrent first boot seeded it already
        for i, cid in enumerate(roster):
            conn.execute(
                "INSERT OR IGNORE INTO issue_characters"
                " (issue_id, character_id, sort_order, is_new)"
                " VALUES (?, ?, ?, 0)", (cur.lastrowid, cid, i))


def issue_status_by_character(
        now: datetime | None = None) -> dict[str, dict]:
    """character_id -> {issue_status, issue_key, is_new, is_resident}
    for every character that has ever been published. Precedence:
    current > grace > archive (most recent archive appearance).
    Characters in no published issue are absent (= unpublished)."""
    now = _parse_issue_dt(now) or issue_now()
    rank = {"current": 3, "grace": 2, "archive": 1}
    out: dict[str, dict] = {}
    for issue in list_issues():
        phase = issue_phase(issue, now)
        if phase not in rank:
            continue
        for entry in issue["characters"]:
            cid = entry["character_id"]
            prev = out.get(cid)
            if prev is None or rank[phase] >= rank[prev["issue_status"]]:
                out[cid] = {
                    "issue_status": phase,
                    "issue_key": issue["issue_key"],
                    "issue_id": issue["id"],
                    "is_new": entry["is_new"],
                    "is_resident": entry["is_resident"],
                }
    return out


def current_and_grace_issues(
        now: datetime | None = None) -> tuple[dict | None, dict | None]:
    now = _parse_issue_dt(now) or issue_now()
    current = grace = None
    for issue in list_issues():
        phase = issue_phase(issue, now)
        if phase == "current":
            current = issue
        elif phase == "grace":
            grace = issue
    return current, grace


def archive_issues(now: datetime | None = None) -> list[dict]:
    """Published issues whose window has ended (grace phase first,
    then archive), newest first. Drafts and future issues are never
    public."""
    now = _parse_issue_dt(now) or issue_now()
    out = []
    for issue in list_issues():
        phase = issue_phase(issue, now)
        if phase in ("grace", "archive"):
            out.append({**issue, "phase": phase})
    out.sort(key=lambda i: i["starts_at"], reverse=True)
    return out


def character_for_llm(character_id: str, device_id: str) -> dict | None:
    """Character dict as the LLM prompt needs it, plus the live persona
    stage / interaction count for this (device, character) pair."""
    c = get_character(character_id)
    if not c:
        return None
    persona = get_persona(device_id, character_id)
    c["_stage"] = persona["relationship_stage"]
    c["_interaction_count"] = persona["interaction_count"]
    # De-AI 1B: reply_count reaches the generation layer too. It
    # differs from interaction_count (which only advances on
    # completed non-crisis exchanges): reply_count is every
    # delivered AI reply for this pair, crisis templates included.
    c["_reply_count"] = reply_count_for(device_id, character_id)
    return c


def reply_count_for(device_id: str, character_id: str) -> int:
    """Delivered AI replies for one (device, character) pair."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ?"
            " AND character_id = ? AND direction = 'ai'",
            (device_id, character_id)).fetchone()
    return int(row[0]) if row else 0


# ---- relationships ----

def get_relationship(device_id: str, character_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT device_id, character_id, status, ended_at, reconnect_until,"
            " created_at, updated_at FROM relationships"
            " WHERE device_id = ? AND character_id = ?",
            (device_id, character_id),
        ).fetchone()
    return dict(row) if row else None


def active_relationship_count(device_id: str) -> int:
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM relationships WHERE device_id = ? AND status = 'active'",
            (device_id,),
        ).fetchone()
    return row[0]


def list_relationships(device_id: str, include_expired_ended: bool = False) -> list[dict]:
    """User-visible relationships: active ones, plus ended ones still
    inside their 30-day reconnect window. Ended rows past the window
    are invisible to the user (data stays encrypted on the server)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT device_id, character_id, status, ended_at, reconnect_until,"
            " created_at, updated_at FROM relationships WHERE device_id = ? ORDER BY created_at",
            (device_id,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d["status"] in ("active", "paused"):
            out.append(d)
        elif include_expired_ended:
            out.append(d)
        elif d.get("reconnect_until") and d["reconnect_until"] >= _today():
            out.append(d)
    return out


def _relationship_row(conn, device_id: str, character_id: str) -> dict | None:
    row = conn.execute(
        "SELECT device_id, character_id, status, ended_at, reconnect_until,"
        " created_at, updated_at FROM relationships"
        " WHERE device_id = ? AND character_id = ?",
        (device_id, character_id),
    ).fetchone()
    return dict(row) if row else None


def _active_relationship_count_conn(conn, device_id: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM relationships"
        " WHERE device_id = ? AND status = 'active'",
        (device_id,),
    ).fetchone()[0]


def _reconnect_relationship_conn(conn, device_id: str, character_id: str,
                                 max_active: int | None = None) -> dict:
    """Reconnect inside the caller's transaction (see
    reconnect_relationship for the rules)."""
    rel = _relationship_row(conn, device_id, character_id)
    if not rel:
        raise ValueError("relationship not found")
    if rel["status"] == "active":
        return rel
    if rel["status"] == "paused":
        # Legacy paused rows (pre-unlimited rules) reactivate freely;
        # no tier limits how many pen pals are active at once.
        conn.execute(
            "UPDATE relationships SET status = 'active', updated_at = ?"
            " WHERE device_id = ? AND character_id = ?"
            " AND status = 'paused'",
            (_now_iso(), device_id, character_id),
        )
        return _relationship_row(conn, device_id, character_id)
    if not rel.get("reconnect_until") or rel["reconnect_until"] < _today():
        raise ValueError(
            "reconnect window (30 days) has passed; "
            "this relationship is closed to the user")
    conn.execute(
        "UPDATE relationships SET status = 'active', ended_at = NULL,"
        " reconnect_until = NULL, updated_at = ?"
        " WHERE device_id = ? AND character_id = ? AND status = 'ended'",
        (_now_iso(), device_id, character_id),
    )
    return _relationship_row(conn, device_id, character_id)


def _ensure_relationship_conn(conn, device_id: str, character_id: str,
                              max_active: int | None = None) -> dict:
    """Make the relationship active inside the caller's transaction.
    Active pen pals are unlimited on every tier (max_active is a
    legacy ignored parameter); ended still obeys reconnect rules.
    INSERT ... ON CONFLICT DO NOTHING keeps racing creators from
    surfacing an IntegrityError."""
    rel = _relationship_row(conn, device_id, character_id)
    if rel and rel["status"] == "active":
        return rel
    if rel and rel["status"] in ("ended", "paused"):
        return _reconnect_relationship_conn(
            conn, device_id, character_id, max_active)
    now = _now_iso()
    conn.execute(
        "INSERT INTO relationships (device_id, character_id, status,"
        " ended_at, reconnect_until, created_at, updated_at)"
        " VALUES (?, ?, 'active', NULL, NULL, ?, ?)"
        " ON CONFLICT(device_id, character_id) DO NOTHING",
        (device_id, character_id, now, now),
    )
    rel = _relationship_row(conn, device_id, character_id)
    if rel is None or rel["status"] != "active":
        # Only reachable if the row was ended/removed by a writer
        # outside this transaction's lock; surface the reconnect
        # rules instead of pretending the relationship is active.
        return _reconnect_relationship_conn(
            conn, device_id, character_id, max_active)
    return rel


def _immediate_txn(fn):
    """Run fn(conn) in one BEGIN IMMEDIATE transaction: the write
    lock is taken before any check reads, so check-then-write
    sequences serialise instead of racing (same pattern as
    grant_member_choice_unlock)."""
    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = fn(conn)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return result
    finally:
        conn.close()


def start_relationship(device_id: str, character_id: str, max_active: int | None = None) -> dict:
    """Start (or resume) a relationship, atomically; unlimited
    active pen pals. Raises ValueError only when an ended
    relationship's reconnect window has passed. Concurrent starts of the same
    relationship all succeed idempotently — never an IntegrityError."""
    return _immediate_txn(
        lambda conn: _ensure_relationship_conn(
            conn, device_id, character_id, max_active))


def end_relationship(device_id: str, character_id: str) -> dict | None:
    """End a relationship. The 30-day reconnect window starts now.
    Letters/memories are NOT deleted here; only account deletion
    (app/account_deletion.py) hard-deletes them."""
    rel = get_relationship(device_id, character_id)
    if not rel or rel["status"] != "active":
        return rel
    ended = _now_iso()
    reconnect_until = (date.today() + timedelta(days=30)).isoformat()
    with connect() as conn:
        conn.execute(
            "UPDATE relationships SET status = 'ended', ended_at = ?,"
            " reconnect_until = ?, updated_at = ?"
            " WHERE device_id = ? AND character_id = ?",
            (ended, reconnect_until, ended, device_id, character_id),
        )
    return get_relationship(device_id, character_id)


def reconnect_relationship(device_id: str, character_id: str, max_active: int | None = None) -> dict:
    """Reconnect inside the 30-day window (letters + memories intact),
    atomically (window check and update serialise).
    Past the window the relationship is user-side gone (410 in the API);
    the encrypted server data is retained for legal/audit only."""
    return _immediate_txn(
        lambda conn: _reconnect_relationship_conn(
            conn, device_id, character_id, max_active))


def switch_relationship(device_id: str, character_id: str,
                        max_active: int | None = None) -> dict:
    """Legacy compatibility endpoint: activate `character_id`
    WITHOUT pausing anyone. Active pen pals are unlimited now, so
    there is nothing to switch away from; old clients calling this
    simply get the target activated. An ended target still obeys
    the 30-day reconnect window. paused_character_ids is always []."""
    def _switch(conn) -> dict:
        active = _ensure_relationship_conn(conn, device_id, character_id)
        return {"active": active, "paused_character_ids": []}
    return _immediate_txn(_switch)


# ---- letters ----

LETTER_COLUMNS = (
    "id, device_id, character_id, direction, text, status, reply_due_at,"
    " is_first, is_account_first, ai_generated, read_at, user_read_at,"
    " character_read_at,"
    " enclosed_photo, sender_place, sender_country, recipient_place,"
    " recipient_country, cadence_state_snapshot,"
    " cadence_gap_days_snapshot, expedited_at, created_at, replied_at"
)


def _decode_letter(row: dict) -> dict:
    """Letter row with enclosed_photo JSON decoded (None when the
    reply carried no photo / legacy row)."""
    raw = row.get("enclosed_photo")
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        row["enclosed_photo"] = parsed if isinstance(parsed, dict) else None
    elif not isinstance(raw, dict):
        row["enclosed_photo"] = None
    return row


def _character_place(conn, character_id: str) -> tuple[str | None, str | None]:
    """(place, country) postmark snapshot for a character: its city
    as seeded, country from the id prefix (AI01 = digital, no country)."""
    row = conn.execute(
        "SELECT city FROM characters WHERE id = ?", (character_id,)
    ).fetchone()
    city = (row["city"] if row else None) or (BY_ID.get(character_id) or {}).get("city")
    prefix = "".join(ch for ch in character_id if ch.isalpha()).upper()
    country = prefix if prefix and prefix != "AI" else None
    return city, country


def _user_place(conn, device_id: str) -> tuple[str | None, str | None]:
    """(place, country) for the user side: province/state (or country
    code) + country — never a precise city, blank when unset."""
    row = conn.execute(
        "SELECT region_country, region_state FROM devices WHERE device_id = ?",
        (device_id,),
    ).fetchone()
    if not row:
        return None, None
    place = region_label(row["region_country"], row["region_state"]) or None
    return place, row["region_country"]


def _insert_user_letter_conn(conn, device_id: str, character_id: str,
                             text: str, reply_due_at: str,
                             is_first: bool, guarded: bool = False,
                             status: str = "in_transit",
                             is_account_first: bool = False) -> int:
    """Insert one in-transit user letter; returns its id. `guarded`
    is a legacy column kept at 0 (no one-in-transit limit)."""
    sender_place, sender_country = _user_place(conn, device_id)
    recipient_place, recipient_country = _character_place(conn, character_id)
    cur = conn.execute(
        "INSERT INTO letters (device_id, character_id, direction, text, status,"
        " reply_due_at, is_first, is_account_first, ai_generated, sender_place,"
        " sender_country, recipient_place, recipient_country,"
        " one_outstanding_guard, created_at)"
        " VALUES (?, ?, 'user', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, datetime('now'))",
        (device_id, character_id, encrypt_text(text), status, reply_due_at,
         1 if is_first else 0, 1 if is_account_first else 0,
         sender_place, sender_country,
         recipient_place, recipient_country, 0),
    )
    return cur.lastrowid


def create_user_letter(
    device_id: str, character_id: str, text: str, reply_due_at: str,
    is_first: bool, status: str = "replied",
) -> dict:
    """Direct insert with NO send-rule checks. The API send path
    must use create_user_letter_atomically instead; this remains for
    internal seeding/tests that construct letter history directly.
    Seeded history defaults to 'replied' (delivered exchange): an
    in-transit letter must not enter context/memory, so tests that
    need one pass status='in_transit' explicitly."""
    with connect() as conn:
        account_first = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ?"
            " AND direction = 'user'", (device_id,)).fetchone()[0] == 0
        letter_id = _insert_user_letter_conn(
            conn, device_id, character_id, text, reply_due_at, is_first,
            status=status, is_account_first=account_first)
    return get_letter(device_id, letter_id)


class LetterSendRejected(ValueError):
    """A send-rule rejection from create_user_letter_atomically.
    `code` is the stable API error code; the API layer owns the
    HTTP status/detail wording per code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def create_user_letter_atomically(
        device_id: str, character_id: str, text: str, *,
        reply_due_at_first: str, reply_due_at_repeat: str,
        daily_send_cap: int, max_active_characters: int | None = None,
        reply_due_at_first_today: str | None = None,
) -> tuple[dict, bool]:
    """Send one user letter with every send rule enforced in ONE
    BEGIN IMMEDIATE transaction: per-account daily cap, relationship
    start/reconnect (unlimited active), is_first determination and the
    letter insert commit or roll back together. Concurrent sends
    serialise on the write lock, so exactly the sends within the
    caps succeed — the old check-then-insert sequence let N
    concurrent requests all pass the checks and all insert.

    `reply_due_at_first` / `reply_due_at_repeat` are precomputed by
    the caller (plan/crisis dependent). The fast first-reply due
    time applies ONLY to the account's first-ever user letter (any
    recipient): a first letter to another pen pal uses the repeat
    cadence (free +3 days / member+premium +1 day). Letters sent
    while earlier ones are in transit stay unread by the character
    until their own due moment. The stored is_first
    flag still means first letter to THIS character. Returns
    (letter, is_first_to_character).
    Raises LetterSendRejected (daily_send_limit
    / relationship_expired)."""
    def _send(conn) -> tuple[int, bool]:
        sent_today = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ?"
            " AND direction = 'user' AND substr(created_at, 1, 10) = ?",
            (device_id, _today())).fetchone()[0]
        if sent_today >= daily_send_cap:
            raise LetterSendRejected(
                "daily_send_limit",
                f"daily send limit reached ({daily_send_cap} "
                "letter(s) per day)")
        same_today = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ?"
            " AND character_id = ? AND direction = 'user'"
            " AND substr(created_at, 1, 10) = ?",
            (device_id, character_id, _today())).fetchone()[0]
        if same_today >= 1:
            raise LetterSendRejected(
                "character_daily_limit",
                "at most 1 letter per day to the same pen pal")
        try:
            _ensure_relationship_conn(
                conn, device_id, character_id, max_active_characters)
        except ValueError as e:
            code = "relationship_expired"
            raise LetterSendRejected(code, str(e)) from e
        is_first = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ?"
            " AND character_id = ? AND direction = 'user'",
            (device_id, character_id)).fetchone()[0] == 0
        is_account_first = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ?"
            " AND direction = 'user'",
            (device_id,)).fetchone()[0] == 0
        letter_id = _insert_user_letter_conn(
            conn, device_id, character_id, text,
            reply_due_at_first if is_account_first else (
                reply_due_at_first_today
                if sent_today == 0 and reply_due_at_first_today
                else reply_due_at_repeat),
            is_first, is_account_first=is_account_first)
        return letter_id, is_first

    letter_id, is_first = _immediate_txn(_send)
    return get_letter(device_id, letter_id), is_first


def set_letter_cadence_snapshot(letter_id: int, cadence_state: str,
                                gap_days) -> None:
    """Per-letter cadence snapshot (review P1): the reply is
    generated hours/days later, by when persona cadence may have
    moved on (next letter, warm-up consumed). The tone for THIS
    letter's reply must come from the state at its arrival."""
    with connect() as conn:
        conn.execute(
            "UPDATE letters SET cadence_state_snapshot = ?,"
            " cadence_gap_days_snapshot = ? WHERE id = ?",
            (cadence_state, gap_days, letter_id))


def _catalog_for(conn, character_id: str) -> list[dict]:
    """Enclosed-photo catalog honouring candid stock in the DB row
    (the seed ships candid empty; stocked rows join automatically)."""
    row = conn.execute(
        "SELECT candid_photos FROM characters WHERE id = ?", (character_id,)
    ).fetchone()
    candid = []
    if row:
        try:
            parsed = json.loads(row["candid_photos"] or "[]")
        except ValueError:
            parsed = []
        if isinstance(parsed, list):
            candid = parsed
    if not candid:
        candid = (BY_ID.get(character_id) or {}).get("candid_photos") or []
    return enclosed_photo_catalog({"id": character_id, "candid_photos": candid})


# --- enclosed-photo timing: judged, never counted down ---
# A photo travels when the relationship and the letter make it feel
# natural — intimacy (stage/depth) plus content cues in the user's
# letter (personal sharing, asking about the pen pal's life/looks,
# warmth). Reply number only sets a minimum acquaintance and a
# generous backstop so a photo is never withheld forever; it is
# never announced to the user and there is no fixed letter count.
_PHOTO_EARLIEST_REPLY = (2, 4, 7)
_PHOTO_BACKSTOP_REPLY = (6, 12, 18)
_PHOTO_INTIMACY_THRESHOLD = (3, 6, 9)
_PHOTO_CUES = (
    "照片", "相片", "样子", "长什么样", "见面", "想你", "想念",
    "家人", "妈妈", "爸爸", "孩子", "工作", "难过", "开心", "秘密",
    "第一次", "告诉你", "心里话", "朋友", "生活", "日常",
    "photo", "picture", "look like", "meet", "miss you", "family",
    "mother", "father", "work", "sad", "happy", "secret", "friend",
    "my life", "everyday",
)
_STAGE_INTIMACY = {"初识": 0, "熟悉": 1, "默契": 2, "知己": 3}


def _photo_moment(conn, device_id: str, character_id: str,
                  layer_index: int, reply_number: int,
                  user_letter_text: str | None) -> bool:
    """Should the next unsent photo travel with this reply?"""
    earliest = (_PHOTO_EARLIEST_REPLY[layer_index]
                if layer_index < len(_PHOTO_EARLIEST_REPLY)
                else _PHOTO_EARLIEST_REPLY[-1] + 4 * (layer_index - 2))
    if reply_number < earliest:
        return False
    backstop = (_PHOTO_BACKSTOP_REPLY[layer_index]
                if layer_index < len(_PHOTO_BACKSTOP_REPLY)
                else _PHOTO_BACKSTOP_REPLY[-1] + 6 * (layer_index - 2))
    if reply_number >= backstop:
        return True
    # Never two photos in quick succession: at least two replies
    # between enclosures, however warm the letters get.
    last = conn.execute(
        "SELECT MAX(id) AS mid FROM letters WHERE device_id = ?"
        " AND character_id = ? AND direction = 'ai'"
        " AND enclosed_photo IS NOT NULL",
        (device_id, character_id),
    ).fetchone()
    if last and last["mid"]:
        since = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ?"
            " AND character_id = ? AND direction = 'ai' AND id > ?",
            (device_id, character_id, last["mid"]),
        ).fetchone()[0]
        if since < 2:
            return False
    row = conn.execute(
        "SELECT relationship_stage, relationship_depth FROM persona"
        " WHERE device_id = ? AND character_id = ?",
        (device_id, character_id),
    ).fetchone()
    stage = row["relationship_stage"] if row else "初识"
    depth = int(row["relationship_depth"] or 0) if row else 0
    text = (user_letter_text or "").lower()
    cues = min(3, sum(1 for cue in _PHOTO_CUES if cue in text))
    # A long, personal letter is itself a closeness signal.
    if len(text) >= 600:
        cues += 1
    intimacy = (depth * 2 + _STAGE_INTIMACY.get(stage, 0)
                + cues + reply_number // 3)
    threshold = (_PHOTO_INTIMACY_THRESHOLD[layer_index]
                 if layer_index < len(_PHOTO_INTIMACY_THRESHOLD)
                 else _PHOTO_INTIMACY_THRESHOLD[-1]
                 + 3 * (layer_index - 2))
    return intimacy >= threshold


def _pick_enclosed_photo(conn, device_id: str, character_id: str,
                         reply_number: int,
                         user_letter_text: str | None = None) -> dict | None:
    """The next photo to travel with this reply, if the moment is
    right (see _photo_moment): earliest unsent catalog layer, one
    photo per reply, enclosed_photos is the no-repeat record."""
    sent = {
        r["photo_id"] for r in conn.execute(
            "SELECT photo_id FROM enclosed_photos"
            " WHERE device_id = ? AND character_id = ?",
            (device_id, character_id),
        ).fetchall()
    }
    for index, entry in enumerate(_catalog_for(conn, character_id)):
        if entry["photo_id"] in sent:
            continue
        if _photo_moment(conn, device_id, character_id, index,
                         reply_number, user_letter_text):
            return {**entry, "reply_number": reply_number}
        return None
    return None

def _insert_reply_letter(conn, device_id: str, character_id: str, text: str,
                         enclose_photo: bool = True,
                         user_letter_text: str | None = None,
                         generation_metadata: dict | None = None) -> int:
    """Insert an AI reply inside the caller's transaction, enclosing
    a photo when intimacy/content make the moment right (never at a
    fixed reply count) and recording it in
    enclosed_photos in the SAME transaction — a rollback can never
    leave a photo marked sent without its letter, or vice versa.
    Crisis template replies pass enclose_photo=False: no photo
    travels with a crisis letter; the layer catches up next reply."""
    reply_number = conn.execute(
        "SELECT COUNT(*) FROM letters WHERE device_id = ?"
        " AND character_id = ? AND direction = 'ai'",
        (device_id, character_id),
    ).fetchone()[0] + 1
    enclosed = (_pick_enclosed_photo(
        conn, device_id, character_id, reply_number,
        user_letter_text=user_letter_text) if enclose_photo else None)
    sender_place, sender_country = _character_place(conn, character_id)
    recipient_place, recipient_country = _user_place(conn, device_id)
    cur = conn.execute(
        "INSERT INTO letters (device_id, character_id, direction, text, status,"
        " reply_due_at, is_first, ai_generated, enclosed_photo, sender_place,"
        " sender_country, recipient_place, recipient_country,"
        " generation_metadata, created_at)"
        " VALUES (?, ?, 'ai', ?, 'delivered', NULL, 0, 1, ?, ?, ?, ?, ?, ?,"
        " datetime('now'))",
        (device_id, character_id, encrypt_text(text),
         json.dumps(enclosed, ensure_ascii=False) if enclosed else None,
         sender_place, sender_country, recipient_place, recipient_country,
         json.dumps(generation_metadata, ensure_ascii=False)
         if generation_metadata else None),
    )
    reply_id = cur.lastrowid
    if enclosed:
        conn.execute(
            "INSERT OR IGNORE INTO enclosed_photos"
            " (device_id, character_id, photo_id, letter_id, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (device_id, character_id, enclosed["photo_id"], reply_id, _now_iso()),
        )
    return reply_id


def create_reply_letter(device_id: str, character_id: str, text: str,
                        generation_metadata: dict | None = None) -> dict:
    with connect() as conn:
        letter_id = _insert_reply_letter(
            conn, device_id, character_id, text,
            generation_metadata=generation_metadata)
    return get_letter(device_id, letter_id)


def claim_and_create_reply(
    device_id: str, letter_id: int, character_id: str, text: str,
    violation_type: str | None = None,
    generation_metadata: dict | None = None,
) -> dict | None:
    """Claim a user letter and store its reply in ONE transaction.

    The conditional claim (status='in_transit' + rowcount), the
    optional aggregate counter, and the reply insert commit or roll
    back together: a crash/failure after claiming can no longer
    strand the letter as 'replied' with no reply and no retry.
    Returns the reply letter, or None if another processor already
    claimed this letter (caller must not reply or count again).
    """
    letter = get_letter(device_id, letter_id)
    if not letter:
        return None
    replied_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    char_read_at = _character_read_at(letter.get("created_at"), replied_at)
    with connect() as conn:
        cur = conn.execute(
            "UPDATE letters SET status = 'replied', replied_at = ?,"
            " character_read_at = ?, processing_lease_until = NULL,"
            " processing_lease_token = NULL"
            " WHERE id = ? AND device_id = ?"
            " AND status = 'in_transit'",
            (replied_at, char_read_at, letter_id, device_id),
        )
        if cur.rowcount == 0:
            return None
        # Reviewed reply claimed: clear any semantic-review retry
        # state for this letter in the same transaction.
        conn.execute(
            "DELETE FROM review_attempts WHERE letter_id = ?", (letter_id,))
        if violation_type:
            _record_violation(conn, violation_type)
        reply_id = _insert_reply_letter(
            conn, device_id, character_id, text,
            enclose_photo=violation_type is None,
            user_letter_text=(letter or {}).get("text"),
            generation_metadata=generation_metadata,
        )
        if violation_type is None:
            # Outbox: persona advancement for this completed
            # exchange, committed atomically with the reply.
            # Crisis replies never advance relationship state.
            conn.execute(
                "INSERT OR IGNORE INTO interaction_events"
                " (letter_id, device_id, character_id, arrival_at,"
                "  status, created_at)"
                " VALUES (?, ?, ?, ?, 'pending', ?)",
                (letter_id, device_id, character_id,
                 (letter or {}).get("created_at"), _now_iso()))
    return get_letter(device_id, reply_id)


def list_pending_interaction_events(limit: int = 50) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM interaction_events WHERE status = 'pending'"
            " ORDER BY letter_id LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def apply_interaction_event(letter_id: int, compute) -> bool:
    """Advance persona for one outbox event exactly once.

    BEGIN IMMEDIATE serialises processors: the winner reads the
    persona inside the write transaction, ``compute(persona,
    event)`` returns the persona field updates, and the persona
    UPDATE + event completion commit together. A crash rolls
    both back (event stays pending, retried later); a concurrent
    or repeat processor sees status='done' and returns False
    without touching the persona. ``compute`` must not write via
    other connections (read-only lookups are fine under WAL).
    """
    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            event = conn.execute(
                "SELECT * FROM interaction_events WHERE letter_id = ?",
                (letter_id,)).fetchone()
            if event is None or event["status"] != "pending":
                conn.execute("ROLLBACK")
                return False
            device_id, character_id = event["device_id"], event["character_id"]
            _ensure_persona_conn(conn, device_id, character_id)
            row = conn.execute(
                f"SELECT {_PERSONA_COLUMNS} FROM persona"
                " WHERE device_id = ? AND character_id = ?",
                (device_id, character_id)).fetchone()
            persona = _decode_persona(dict(row))
            updates = dict(compute(persona, dict(event)) or {})
            allowed = {"relationship_stage", "traits",
                       "interaction_count", "relationship_depth",
                       "interaction_familiarity", "cadence_state",
                       "cadence_gap_days", "last_interaction_at"}
            sets = {k: v for k, v in updates.items() if k in allowed}
            if "traits" in sets:
                traits = {k: v for k, v in (sets["traits"] or {}).items()
                          if k in DEFAULT_TRAITS}
                merged = dict(DEFAULT_TRAITS)
                merged.update(traits)
                sets["traits"] = json.dumps(
                    {k: max(0.0, min(1.0, float(v)))
                     for k, v in merged.items()}, ensure_ascii=False)
            if "interaction_familiarity" in sets:
                sets["interaction_familiarity"] = max(
                    0.0, min(1.0, float(sets["interaction_familiarity"])))
            if "cadence_state" in sets and sets["cadence_state"] not in (
                    "active", "quiet", "dormant"):
                raise ValueError(
                    f"invalid cadence_state: {sets['cadence_state']!r}")
            if sets:
                sets["updated_at"] = _now_iso()
                conn.execute(
                    "UPDATE persona SET "
                    + ", ".join(f"{k} = ?" for k in sets)
                    + " WHERE device_id = ? AND character_id = ?",
                    (*sets.values(), device_id, character_id))
            conn.execute(
                "UPDATE interaction_events SET status = 'done',"
                " attempts = attempts + 1, completed_at = ?"
                " WHERE letter_id = ? AND status = 'pending'",
                (_now_iso(), letter_id))
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return True
    finally:
        conn.close()


def record_interaction_event_failure(letter_id: int) -> bool:
    """Count one failed processing attempt on a pending outbox
    event (review P2 observability). Only pending rows count:
    a done event's attempts already include its successful try,
    and a deleted event has nothing to age. Returns True when a
    pending row was bumped."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE interaction_events SET attempts = attempts + 1"
            " WHERE letter_id = ? AND status = 'pending'",
            (letter_id,))
        return cur.rowcount > 0


def sent_photo_ids(device_id: str, character_id: str) -> list[str]:
    """Photo ids already enclosed to this user by this character."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT photo_id FROM enclosed_photos"
            " WHERE device_id = ? AND character_id = ? ORDER BY created_at",
            (device_id, character_id),
        ).fetchall()
    return [r["photo_id"] for r in rows]


def reply_counts_by_character(device_id: str) -> dict[str, int]:
    """Delivered AI replies per character (photo-layer grandfathering
    + album state), EXCLUDING crisis template replies: a crisis
    letter carries no enclosed photo, so it must not advance the
    album layer either (review 2026-12-21 P2). Crisis replies are
    identified by template text, same as the migration path."""
    from . import crisis as _crisis
    counts: dict[str, int] = {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT character_id, text FROM letters"
            " WHERE device_id = ? AND direction = 'ai'",
            (device_id,),
        ).fetchall()
    for r in rows:
        if _crisis.is_crisis_template(decrypt_or_keep(r["text"] or "")):
            continue
        counts[r["character_id"]] = counts.get(r["character_id"], 0) + 1
    return counts


def sent_photos_by_character(device_id: str) -> dict[str, list[str]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT character_id, photo_id FROM enclosed_photos"
            " WHERE device_id = ? ORDER BY created_at",
            (device_id,),
        ).fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["character_id"], []).append(r["photo_id"])
    return out


LEGACY_PHOTO_GRANDFATHER_MIGRATION = (
    "migration.legacy_photo_grandfather_v1")


def _migrate_enclosed_photos() -> None:
    """ONE-TIME grandfathering of pre-judged-timing photo access.

    Before this change a life photo was visible once the ordinary
    (non-crisis) reply count reached its legacy threshold
    (2nd / 5th / 9th, candid 13th+), whether or not it had actually
    travelled with a letter; visibility is now received-only
    (enclosed_photos). On the first startup of the new code, every
    photo a user could already see under the old rule gains its
    enclosed record — attached to the threshold reply when that
    letter carries no photo yet, else to the next ordinary reply
    without one, else recorded without a carrier letter (the album
    keeps it; no other photo is overwritten). Crisis template
    replies never count toward the threshold and never carry, the
    same rule reply_counts_by_character used for the old arm — so
    a crisis reply sitting on the threshold no longer loses the
    photo the old count had already opened.

    Guarded by a settings marker written in the SAME transaction:
    this runs exactly once, over correspondence that predates the
    judged timing. Re-running it on later startups would backfill
    fixed-count photos into new correspondence and defeat the
    judged timing, so after the marker exists it is a no-op.
    """
    from . import crisis as _crisis

    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            marker = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                (LEGACY_PHOTO_GRANDFATHER_MIGRATION,)).fetchone()
            if marker is not None and marker["value"] == "1":
                conn.execute("COMMIT")
                return
            rows = conn.execute(
                "SELECT id, device_id, character_id, text, enclosed_photo"
                " FROM letters WHERE direction = 'ai' ORDER BY device_id,"
                " character_id, id"
            ).fetchall()
            sent = {
                (r["device_id"], r["character_id"], r["photo_id"])
                for r in conn.execute(
                    "SELECT device_id, character_id, photo_id"
                    " FROM enclosed_photos"
                ).fetchall()
            }
            # A letter already carrying a photo whose no-repeat
            # record is missing (legacy partial writes) keeps it:
            # record it, never reassign.
            for r in rows:
                if not r["enclosed_photo"]:
                    continue
                try:
                    carried = json.loads(r["enclosed_photo"])
                except (TypeError, ValueError):
                    continue
                photo_id = (carried.get("photo_id")
                            if isinstance(carried, dict) else None)
                key = (r["device_id"], r["character_id"], photo_id)
                if photo_id and key not in sent:
                    conn.execute(
                        "INSERT OR IGNORE INTO enclosed_photos"
                        " (device_id, character_id, photo_id, letter_id,"
                        " created_at) VALUES (?, ?, ?, ?, ?)",
                        (r["device_id"], r["character_id"], photo_id,
                         r["id"], _now_iso()),
                    )
                    sent.add(key)
            # Ordinary (non-crisis) replies per pair, in order; the
            # old visibility arm counted exactly these.
            ordinary: dict[tuple[str, str], list] = {}
            for r in rows:
                if _crisis.is_crisis_template(
                        decrypt_or_keep(r["text"] or "")):
                    continue
                ordinary.setdefault(
                    (r["device_id"], r["character_id"]), []).append(r)
            catalogs: dict[str, list[dict]] = {}
            claimed_ids: set[int] = set()
            for (device_id, cid), replies in ordinary.items():
                if cid not in catalogs:
                    catalogs[cid] = _catalog_for(conn, cid)
                for entry in catalogs[cid]:
                    required = entry["required_replies"]
                    if len(replies) < required:
                        continue
                    key = (device_id, cid, entry["photo_id"])
                    if key in sent:
                        continue
                    carrier = next(
                        (r for r in replies[required - 1:]
                         if not r["enclosed_photo"]
                         and r["id"] not in claimed_ids), None)
                    # No free carrier (threshold letter already
                    # claimed/carrying, rest too): record album
                    # visibility WITHOUT a carrier letter — never
                    # stack a second photo onto a claimed letter
                    # (review P2 fallback branch).
                    letter_id = (carrier["id"] if carrier is not None
                                 else None)
                    if carrier is not None:
                        enclosed = {**entry, "reply_number": required}
                        conn.execute(
                            "UPDATE letters SET enclosed_photo = ?"
                            " WHERE id = ? AND enclosed_photo IS NULL",
                            (json.dumps(enclosed, ensure_ascii=False),
                             carrier["id"]),
                        )
                        claimed_ids.add(carrier["id"])
                    conn.execute(
                        "INSERT OR IGNORE INTO enclosed_photos"
                        " (device_id, character_id, photo_id, letter_id,"
                        " created_at) VALUES (?, ?, ?, ?, ?)",
                        (device_id, cid, entry["photo_id"], letter_id,
                         _now_iso()),
                    )
                    sent.add(key)
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, '1')"
                " ON CONFLICT(key) DO UPDATE SET value = '1'",
                (LEGACY_PHOTO_GRANDFATHER_MIGRATION,),
            )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()


def get_letter(device_id: str, letter_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            f"SELECT {LETTER_COLUMNS} FROM letters WHERE device_id = ? AND id = ?",
            (device_id, letter_id),
        ).fetchone()
    return _decode_letter(_decrypt_row(dict(row))) if row else None


def list_thread(device_id: str, character_id: str) -> list[dict]:
    """Whole thread for one character, oldest first (decrypted in memory)."""
    with connect() as conn:
        rows = conn.execute(
            f"SELECT {LETTER_COLUMNS} FROM letters"
            " WHERE device_id = ? AND character_id = ? ORDER BY id ASC",
            (device_id, character_id),
        ).fetchall()
    return [_decode_letter(r) for r in _decrypt_rows([dict(r) for r in rows])]


def list_all_letters(device_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            f"SELECT {LETTER_COLUMNS} FROM letters WHERE device_id = ? ORDER BY id DESC",
            (device_id,),
        ).fetchall()
    return [_decode_letter(r) for r in _decrypt_rows([dict(r) for r in rows])]


def outstanding_letter(device_id: str, character_id: str) -> dict | None:
    """Latest in-transit user letter for this character, if any
    (informational only; multiple may be in transit unread)."""
    with connect() as conn:
        row = conn.execute(
            f"SELECT {LETTER_COLUMNS} FROM letters"
            " WHERE device_id = ? AND character_id = ? AND direction = 'user'"
            " AND status = 'in_transit' ORDER BY id DESC LIMIT 1",
            (device_id, character_id),
        ).fetchone()
    return _decode_letter(_decrypt_row(dict(row))) if row else None


def count_user_letters(device_id: str, character_id: str) -> int:
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ? AND character_id = ?"
            " AND direction = 'user'",
            (device_id, character_id),
        ).fetchone()
    return row[0]


def count_today_sends_to(device_id: str, character_id: str) -> int:
    with connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ?"
            " AND character_id = ? AND direction = 'user'"
            " AND substr(created_at, 1, 10) = ?",
            (device_id, character_id, _today())).fetchone()[0]


def count_today_sends(device_id: str, day: str | None = None) -> int:
    """User letters sent today (per-user daily cap — not per character)."""
    day = day or _today()
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ? AND direction = 'user'"
            " AND substr(created_at, 1, 10) = ?",
            (device_id, day),
        ).fetchone()
    return row[0]


def _due_bound(day: str) -> str:
    """Normalize a due-check bound for lexicographic comparison with
    stored reply_due_at values (new rows: full UTC ISO timestamps;
    legacy rows: date-only, due that day). A date-only bound means
    "end of that day" (internal/test time simulation); a timestamp
    bound is used as-is. Legacy date-only stored values are read as end of that day
    (same as membership.delivery_stage) via the CASE in the due
    queries — one semantics everywhere (review2 P2)."""
    text = str(day).strip()
    if len(text) == 10:
        return text + "T23:59:59+00:00"
    return text


def due_user_letters(device_id: str, day: str) -> list[dict]:
    """In-transit user letters whose reply is due at or before `day`
    (a UTC timestamp, or a date meaning end of that day)."""
    with connect() as conn:
        rows = conn.execute(
            f"SELECT {LETTER_COLUMNS} FROM letters"
            " WHERE device_id = ? AND direction = 'user' AND status = 'in_transit'"
            " AND reply_due_at IS NOT NULL AND"
            " (CASE WHEN length(reply_due_at) = 10"
            "  THEN reply_due_at || 'T23:59:59+00:00'"
            "  ELSE reply_due_at END) <= ? ORDER BY id ASC",
            (device_id, _due_bound(day)),
        ).fetchall()
    return [_decode_letter(r) for r in _decrypt_rows([dict(r) for r in rows])]


def devices_with_due_letters(day: str) -> list[str]:
    """Device ids that have at least one in-transit user letter whose
    reply is due on or before `day` — i.e. exactly the devices the
    reply scheduler needs to visit. Letters that fail (LLM error, no
    LLM configured) stay in_transit, so they show up again next pass
    and are retried instead of being dropped."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT device_id FROM letters"
            " WHERE direction = 'user' AND status = 'in_transit'"
            " AND reply_due_at IS NOT NULL AND"
            " (CASE WHEN length(reply_due_at) = 10"
            "  THEN reply_due_at || 'T23:59:59+00:00'"
            "  ELSE reply_due_at END) <= ? ORDER BY device_id",
            (_due_bound(day),),
        ).fetchall()
    return [r["device_id"] for r in rows]


# ---- reply scheduler runs (aggregates only) ----

SCHEDULER_RUN_COLUMNS = (
    "id, started_at, finished_at, day, devices, processed, replied,"
    " queued, failed, llm_unavailable, error_counts, error"
)


def _decode_scheduler_run(row: dict) -> dict:
    try:
        row["error_counts"] = json.loads(row.get("error_counts") or "{}")
    except ValueError:
        row["error_counts"] = {}
    if not isinstance(row["error_counts"], dict):
        row["error_counts"] = {}
    row["llm_unavailable"] = bool(row.get("llm_unavailable"))
    return row


def record_scheduler_run(run: dict) -> dict:
    """Persist one scheduler pass (counts only). `run` carries
    started_at / finished_at / day / devices / processed / replied /
    queued / failed / llm_unavailable / error_counts (dict of failure
    code -> count) / error (top-level pass error, if any)."""
    error_counts = run.get("error_counts") or {}
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO scheduler_runs (started_at, finished_at, day, devices,"
            " processed, replied, queued, failed, llm_unavailable, error_counts, error)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run["started_at"], run.get("finished_at"), run["day"],
                run.get("devices", 0), run.get("processed", 0),
                run.get("replied", 0), run.get("queued", 0),
                run.get("failed", 0),
                1 if run.get("llm_unavailable") else 0,
                json.dumps(error_counts, ensure_ascii=False),
                run.get("error"),
            ),
        )
        run_id = cur.lastrowid
    return get_scheduler_run(run_id)


def get_scheduler_run(run_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            f"SELECT {SCHEDULER_RUN_COLUMNS} FROM scheduler_runs WHERE id = ?",
            (run_id,),
        ).fetchone()
    return _decode_scheduler_run(dict(row)) if row else None


def list_scheduler_runs(limit: int = 20) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            f"SELECT {SCHEDULER_RUN_COLUMNS} FROM scheduler_runs"
            " ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_decode_scheduler_run(dict(r)) for r in rows]


def scheduler_summary() -> dict:
    """Aggregate scheduler stats for the admin dashboard: totals across
    all passes plus the most recent pass (counts only)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS runs, COALESCE(SUM(processed), 0) AS processed,"
            " COALESCE(SUM(replied), 0) AS replied, COALESCE(SUM(queued), 0) AS queued,"
            " COALESCE(SUM(failed), 0) AS failed FROM scheduler_runs"
        ).fetchone()
        last = conn.execute(
            f"SELECT {SCHEDULER_RUN_COLUMNS} FROM scheduler_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return {
        "runs": row["runs"],
        "processed": row["processed"],
        "replied": row["replied"],
        "queued": row["queued"],
        "failed": row["failed"],
        "last_run": _decode_scheduler_run(dict(last)) if last else None,
    }


def _character_read_at(created_at: str | None, replied_at: str) -> str | None:
    """When the character 'read' the user's letter, as recorded when the
    reply is generated. This is NOT a precise timestamp anyone observed:
    it is derived as replied_at minus the smaller of 3 hours and half
    the sent -> replied interval, truncated to the minute, and clamped
    inside [sent, replied] — so it never claims second-level precision
    and never lands in the future or before the letter was sent.
    (Comparisons are minute-granularity by design: when sent and
    replied fall in the same minute, the truncated value is that minute,
    which can read up to 59s before the sent second — it still denotes
    the same minute, not an earlier moment.)"""
    try:
        sent = datetime.fromisoformat((created_at or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    try:
        replied = datetime.fromisoformat(replied_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    if replied.tzinfo is None:
        replied = replied.replace(tzinfo=timezone.utc)
    interval = (replied - sent).total_seconds()
    if interval <= 0:
        return sent.replace(second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    read_at = replied - timedelta(seconds=min(3 * 3600, interval / 2))
    read_at = max(sent, min(read_at, replied))
    return read_at.replace(second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")


def mark_letter_replied(device_id: str, letter_id: int) -> dict | None:
    """Atomically claim a user letter for replying.

    The UPDATE only fires while status is still 'in_transit', so
    concurrent processors (manual process-due vs scheduler, or the
    synchronous crisis reply vs both) cannot each produce a reply:
    exactly one caller gets the letter back, the rest get None and
    must not create a reply or record counters. Callers claim
    BEFORE creating the reply letter.
    """
    letter = get_letter(device_id, letter_id)
    if not letter:
        return None
    replied_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    char_read_at = _character_read_at(letter.get("created_at"), replied_at)
    with connect() as conn:
        cur = conn.execute(
            "UPDATE letters SET status = 'replied', replied_at = ?,"
            " character_read_at = ? WHERE id = ? AND device_id = ?"
            " AND status = 'in_transit'",
            (replied_at, char_read_at, letter_id, device_id),
        )
        if cur.rowcount == 0:
            return None
    return get_letter(device_id, letter_id)


def mark_letter_read(device_id: str, letter_id: int) -> dict | None:
    """Mark an AI reply as read. First call only: user_read_at (and the
    legacy read_at, kept for backward compatibility) are set once and
    never overwritten. Returns the letter; the +1 read point is awarded
    once only (see main.read_letter)."""
    letter = get_letter(device_id, letter_id)
    if not letter or letter["direction"] != "ai":
        return letter
    if not letter.get("user_read_at") and not letter.get("read_at"):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with connect() as conn:
            conn.execute(
                "UPDATE letters SET read_at = ?, user_read_at = ?"
                " WHERE id = ? AND device_id = ?",
                (now, now, letter_id, device_id),
            )
    return get_letter(device_id, letter_id)


def count_unread_replies(device_id: str) -> int:
    """Delivered AI replies the user has not opened yet. Unread is
    judged by user_read_at (falling back to the legacy read_at, so
    replies marked read before this change still count as read)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ? AND direction = 'ai'"
            " AND status = 'delivered' AND user_read_at IS NULL AND read_at IS NULL",
            (device_id,),
        ).fetchone()
    return row[0]


# ---- memories (per device x character) ----

# MEMORY_KINDS is defined once in app/consolidation_schema.py (the
# structured-output contract) and imported at the top of this module,
# so the DB layer and the schema validator can never drift apart.

# Current-state reads go through the current revision (定稿 §2.1);
# legacy NULL-pointer rows fall back to the synced cache columns
# until backfilled. Operational state (importance ranking,
# recall_count, faded, disabled) lives on memories; fact fields
# (kind/text/entity/fact_key/confidence/status/validity) come from
# the revision.
_MEMORY_SELECT = (
    "SELECT m.id, m.device_id, m.character_id,"
    " COALESCE(r.kind, m.kind) AS kind,"
    " COALESCE(r.text, m.text) AS text,"
    " m.importance AS importance,"
    " COALESCE(r.emotion, m.emotion) AS emotion,"
    " m.recall_count, m.last_recalled_at, m.faded, m.disabled,"
    " m.current_revision_id, m.created_at, m.updated_at,"
    " r.revision_no, COALESCE(r.entity, 'user') AS entity,"
    " COALESCE(r.fact_key, 'other') AS fact_key, r.subject_id,"
    " r.valid_from, r.valid_to, r.valid_until, r.event_time,"
    " r.time_precision, COALESCE(r.confidence, 'medium') AS confidence,"
    " COALESCE(r.status, 'active') AS status, r.superseded_by,"
    " r.update_reason, r.system_from, r.change_reason,"
    " COALESCE(a.anchor, 0) AS anchor"
    " FROM memories m"
    " LEFT JOIN memory_revisions r"
    "   ON r.revision_id = m.current_revision_id"
    " LEFT JOIN memory_anchor a ON a.memory_id = m.id"
)
MEMORY_COLUMNS = (
    "id, device_id, character_id, kind, text, importance, emotion, recall_count,"
    " last_recalled_at, faded, disabled, created_at, updated_at"
)

# Hard cap per (device, character): beyond this, creating a memory
# evicts the weakest existing one (faded first, then lowest
# importance, then oldest) so storage and context cost stay bounded.
MAX_MEMORIES_PER_CHARACTER = 300

_INACTIVE_STATUSES = ("superseded", "historical", "resolved")


def normalize_importance(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.5
    if isinstance(value, int) and not isinstance(value, bool):
        return 0.9 if v >= 3 else (0.7 if v == 2 else 0.5)
    return max(0.1, min(1.0, v))


def list_memories(device_id: str, character_id: str, include_faded: bool = False,
                  include_disabled: bool = False, limit: int | None = 300,
                  include_inactive: bool = False) -> list[dict]:
    """Current memories for one (device, character), strongest first.

    User-disabled memories are excluded unless include_disabled
    (management API / dedupe). Superseded/historical/resolved
    current revisions are excluded unless include_inactive — an
    old fact must never be injected in the present tense (定稿
    §2.3/§10); disputed memories stay visible and are annotated
    at injection time. Always LIMITed (default 300)."""
    q = _MEMORY_SELECT + " WHERE m.device_id = ? AND m.character_id = ?"
    if not include_faded:
        q += " AND m.faded = 0"
    if not include_disabled:
        q += " AND m.disabled = 0"
    if not include_inactive:
        q += (" AND COALESCE(r.status, 'active') NOT IN"
              " ('superseded', 'historical', 'resolved')")
    q += " ORDER BY m.importance DESC, m.created_at DESC"
    params: tuple = (device_id, character_id)
    if limit is not None:
        q += " LIMIT ?"
        params = (*params, max(1, int(limit)))
    with connect() as conn:
        rows = conn.execute(q, params).fetchall()
    return _decrypt_rows([dict(r) for r in rows])


def count_memories(device_id: str, character_id: str) -> int:
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE device_id = ? AND character_id = ?",
            (device_id, character_id)).fetchone()
    return row[0]


def _erase_memory_conn(conn, memory_id: int) -> bool:
    """Hard-erase one memory and every derived row, FK order,
    inside the caller's transaction. Used by the tombstone
    protocol (user deletion), internal dedupe/eviction (not user
    deletion commitments — a rollback resurrecting a deduped or
    evicted duplicate is re-processed, never a privacy promise),
    and recovery replay. Idempotent."""
    row = conn.execute(
        "SELECT device_id, character_id FROM memories WHERE id = ?",
        (memory_id,)).fetchone()
    if row is None:
        return False
    # Derived objects that used this memory as a lineage source
    # lose their basis: invalidate descendants before cutting edges.
    _invalidate_lineage_descendants_conn(
        conn, str(memory_id), "memory")
    conn.execute(
        "DELETE FROM content_lineage WHERE"
        " (derived_id = ? AND derived_type = 'memory')"
        " OR (source_id = ? AND source_type = 'memory')",
        (str(memory_id), str(memory_id)))
    conn.execute(
        "DELETE FROM content_eligibility WHERE source_id = ?"
        " AND source_type = 'memory'", (str(memory_id),))
    conn.execute("DELETE FROM memory_usage WHERE memory_id = ?",
                 (memory_id,))
    conn.execute("DELETE FROM correction_log WHERE target_memory_id = ?",
                 (memory_id,))
    conn.execute("DELETE FROM memory_sources WHERE memory_id = ?",
                 (memory_id,))
    conn.execute(
        "DELETE FROM memory_control_events WHERE memory_id = ?",
        (memory_id,))
    for _t in ("memory_embeddings", "memory_anchor_events"):
        if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = ?", (_t,)).fetchone():
            conn.execute(
                f"DELETE FROM {_t} WHERE memory_id = ?", (memory_id,))
    conn.execute("DELETE FROM memory_anchor WHERE memory_id = ?",
                 (memory_id,))
    conn.execute(
        "UPDATE memories SET current_revision_id = NULL WHERE id = ?",
        (memory_id,))
    subject_ids = [r[0] for r in conn.execute(
        "SELECT DISTINCT subject_id FROM memory_revisions"
        " WHERE memory_id = ? AND subject_id IS NOT NULL",
        (memory_id,)).fetchall()]
    conn.execute("DELETE FROM memory_revisions WHERE memory_id = ?",
                 (memory_id,))
    conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
    for subject_id in subject_ids:
        conn.execute(
            "DELETE FROM memory_subjects WHERE subject_id = ?"
            " AND NOT EXISTS (SELECT 1 FROM memory_revisions"
            "  WHERE subject_id = ?)", (subject_id, subject_id))
    return True


def _lineage_descendants_conn(conn, source_id: str,
                              source_type: str) -> list[tuple]:
    seen = {(source_id, source_type)}
    frontier = [(source_id, source_type)]
    descendants = []
    while frontier:
        nxt = []
        for sid, stype in frontier:
            for r in conn.execute(
                    "SELECT derived_id, derived_type"
                    " FROM content_lineage WHERE source_id = ?"
                    " AND source_type = ?", (sid, stype)).fetchall():
                key = (r[0], r[1])
                if key not in seen:
                    seen.add(key)
                    descendants.append(key)
                    nxt.append(key)
        frontier = nxt
    return descendants


def _delete_memory_vectors_conn(conn, memory_id) -> None:
    """Purge stored embedding rows for one memory inside the
    caller's transaction (Batch 4 dual-review P1). No-op on
    pre-Batch-4 databases without the table."""
    try:
        mid = int(memory_id)
    except (TypeError, ValueError):
        return
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table'"
            " AND name = 'memory_embeddings'").fetchone():
        conn.execute(
            "DELETE FROM memory_embeddings WHERE memory_id = ?",
            (mid,))


def _mark_deletion_pending_conn(conn, source_id: str,
                                source_type: str) -> None:
    """Tighten one object to pending/deletion_pending (version
    bump, so in-flight publish snapshots die). Never loosens an
    ineligible (e.g. crisis) record to pending."""
    row = conn.execute(
        "SELECT eligibility FROM content_eligibility"
        " WHERE source_id = ? AND source_type = ?",
        (source_id, source_type)).fetchone()
    if row is not None and row[0] == "ineligible":
        return
    conn.execute(
        "INSERT INTO content_eligibility (source_id, source_type,"
        " risk_class, eligibility, reason_code, policy_version,"
        " eligibility_version, evaluated_at)"
        " VALUES (?, ?, 'unknown', 'pending', 'deletion_pending',"
        " 1, 1, ?)"
        " ON CONFLICT(source_id, source_type) DO UPDATE SET"
        " eligibility = 'pending',"
        " reason_code = 'deletion_pending',"
        " eligibility_version ="
        "  content_eligibility.eligibility_version + 1,"
        " evaluated_at = excluded.evaluated_at",
        (source_id, source_type, _now_iso()))
    if source_type == "memory":
        _delete_memory_vectors_conn(conn, source_id)


def _invalidate_lineage_descendants_conn(conn, source_id: str,
                                         source_type: str) -> None:
    """Mark every transitive lineage descendant ineligible (same
    semantics as eligibility.set_eligibility cascade, but inside
    an existing transaction/connection)."""
    descendants = _lineage_descendants_conn(
        conn, source_id, source_type)
    now = _now_iso()
    for did, dtype in descendants:
        conn.execute(
            "INSERT INTO content_eligibility (source_id, source_type,"
            " risk_class, eligibility, reason_code, policy_version,"
            " eligibility_version, evaluated_at)"
            " VALUES (?, ?, 'unknown', 'ineligible',"
            " 'source_deleted', 1, 1, ?)"
            " ON CONFLICT(source_id, source_type) DO UPDATE SET"
            " eligibility = 'ineligible',"
            " reason_code = 'source_deleted',"
            " eligibility_version ="
            "  content_eligibility.eligibility_version + 1,"
            " evaluated_at = excluded.evaluated_at",
            (did, dtype, now))
        if dtype == "memory":
            _delete_memory_vectors_conn(conn, did)


def _evict_weakest_memory(conn, device_id: str, character_id: str) -> None:
    row = conn.execute(
        "SELECT id FROM memories WHERE device_id = ? AND character_id = ?"
        " ORDER BY faded DESC, disabled DESC, importance ASC, created_at ASC"
        " LIMIT 1", (device_id, character_id)).fetchone()
    if row:
        _erase_memory_conn(conn, int(row[0]))


def _validate_fact_fields(fields: dict) -> None:
    if fields.get("entity") is not None \
            and fields["entity"] not in ENTITIES:
        raise ValueError(f"unknown entity: {fields['entity']}")
    if fields.get("fact_key") is not None \
            and fields["fact_key"] not in FACT_KEYS:
        raise ValueError(f"unknown fact_key: {fields['fact_key']}")
    if fields.get("confidence") is not None \
            and fields["confidence"] not in CONFIDENCES:
        raise ValueError(f"unknown confidence: {fields['confidence']}")
    if fields.get("status") is not None \
            and fields["status"] not in MEMORY_STATUSES:
        raise ValueError(f"unknown status: {fields['status']}")
    if fields.get("update_reason") is not None \
            and fields["update_reason"] not in UPDATE_REASONS:
        raise ValueError(
            f"unknown update_reason: {fields['update_reason']}")


def create_memory(
    device_id: str, character_id: str, kind: str, text: str, importance: float = 0.5,
    emotion: str | None = None, eligibility_pending: bool = False,
    entity: str = "user", fact_key: str = "other",
    subject_label: str | None = None, confidence: str | None = None,
    status: str = "active", update_reason: str | None = None,
    valid_from: str | None = None, valid_to: str | None = None,
    valid_until: str | None = None, event_time: str | None = None,
    time_precision: str | None = None,
    source_letter_ids: list[int] | None = None,
    evidence_type: str = "direct",
    source_run_id: str | None = None,
    change_reason: str = "create",
) -> dict:
    """Create a memory as identity row + first immutable revision
    in ONE transaction (circular FK insert order: memories with
    NULL pointer -> revision -> CAS backfill).

    eligibility_pending=True additionally writes the
    content_eligibility pending record in the same transaction
    (Batch 1 review round 2): a crash can never leave a derived
    memory with no eligibility record for lazy text evaluation to
    resurrect. source_letter_ids record memory_sources evidence
    bound to the first revision."""
    if kind not in MEMORY_KINDS:
        raise ValueError(f"unknown memory kind: {kind}")
    _validate_fact_fields({
        "entity": entity, "fact_key": fact_key,
        "confidence": confidence, "status": status,
        "update_reason": update_reason})
    if confidence is None:
        confidence = "low" if kind == "insight" else "medium"
    now = _now_iso()
    with connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE device_id = ? AND character_id = ?",
            (device_id, character_id)).fetchone()[0]
        while count >= MAX_MEMORIES_PER_CHARACTER:
            _evict_weakest_memory(conn, device_id, character_id)
            count -= 1
        if eligibility_pending:
            from . import eligibility as _eligibility
            _eligibility.ensure_tables(conn)
        cur = conn.execute(
            "INSERT INTO memories (device_id, character_id, kind, text, importance,"
            " emotion, current_revision_id, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)",
            (device_id, character_id, kind, encrypt_text(text),
             normalize_importance(importance), emotion, now, now),
        )
        row_id = cur.lastrowid
        subject_id = None
        if subject_label:
            subject_id = _get_or_create_subject(
                conn, device_id, character_id, subject_label)
        revision_id = _insert_revision(
            conn, memory_id=row_id, device_id=device_id,
            character_id=character_id,
            fields={"kind": kind, "text": text, "entity": entity,
                    "fact_key": fact_key, "subject_id": subject_id,
                    "valid_from": valid_from, "valid_to": valid_to,
                    "valid_until": valid_until,
                    "event_time": event_time,
                    "time_precision": time_precision,
                    "confidence": confidence,
                    "importance": normalize_importance(importance),
                    "emotion": emotion, "status": status,
                    "update_reason": update_reason},
            expected_current_revision_id=None,
            change_reason=change_reason, recorded_at=now,
            source_run_id=source_run_id)
        for letter_id in (source_letter_ids or []):
            _add_memory_source(
                conn, memory_id=row_id, revision_id=revision_id,
                device_id=device_id, character_id=character_id,
                letter_id=int(letter_id), evidence_type=evidence_type)
        if eligibility_pending:
            conn.execute(
                "INSERT INTO content_eligibility (source_id, source_type,"
                " risk_class, eligibility, reason_code, policy_version,"
                " eligibility_version, evaluated_at)"
                " VALUES (?, 'memory', 'unknown', 'pending',"
                " 'pending_publish', 1, 1, ?)",
                (str(row_id), now))
    return get_memory(row_id)


def get_memory(row_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            _MEMORY_SELECT + " WHERE m.id = ?", (row_id,)).fetchone()
    return _decrypt_row(dict(row)) if row else None


def list_memory_revisions(memory_id: int) -> list[dict]:
    """Full immutable history, oldest first (text decrypted)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM memory_revisions WHERE memory_id = ?"
            " ORDER BY revision_no", (memory_id,)).fetchall()
    return _decrypt_rows([dict(r) for r in rows])


def append_memory_revision(memory_id: int, fields: dict, *,
                           expected_current_revision_id=None,
                           change_reason: str = "update",
                           source_letter_ids: list[int] | None = None,
                           evidence_type: str = "direct",
                           source_run_id: str | None = None) -> dict:
    """Append a revision copying current fact fields overridden by
    ``fields`` (plaintext text when supplied). CAS-guarded when
    expected_current_revision_id is given; otherwise the current
    pointer read inside the transaction is the expectation.
    Returns the updated current memory dict."""
    _validate_fact_fields(fields)
    if fields.get("kind") is not None \
            and fields["kind"] not in MEMORY_KINDS:
        raise ValueError(f"unknown memory kind: {fields['kind']}")
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            memory = conn.execute(
                "SELECT * FROM memories WHERE id = ?",
                (memory_id,)).fetchone()
            if memory is None:
                raise KeyError(f"memory {memory_id} not found")
            memory = dict(memory)
            current = _ensure_current_revision(conn, memory)
            merged = {f: current.get(f) for f in _REVISION_FIELDS}
            merged["text"] = decrypt_or_keep(current["text"])
            for key, value in fields.items():
                if key == "subject_label":
                    merged["subject_id"] = _get_or_create_subject(
                        conn, memory["device_id"],
                        memory["character_id"], value) if value else None
                elif key in _REVISION_FIELDS:
                    merged[key] = value
            expected = expected_current_revision_id
            if expected is None:
                expected = current["revision_id"]
            revision_id = _insert_revision(
                conn, memory_id=memory_id,
                device_id=memory["device_id"],
                character_id=memory["character_id"], fields=merged,
                expected_current_revision_id=expected,
                change_reason=change_reason,
                source_run_id=source_run_id)
            if source_letter_ids is None:
                # No new evidence supplied: provenance carries
                # forward (supersede/status revisions keep the
                # evidence of the fact they retire).
                _inherit_memory_sources_conn(
                    conn, memory_id=memory_id,
                    from_revision_id=current["revision_id"],
                    to_revision_id=revision_id)
            for letter_id in (source_letter_ids or []):
                _add_memory_source(
                    conn, memory_id=memory_id,
                    revision_id=revision_id,
                    device_id=memory["device_id"],
                    character_id=memory["character_id"],
                    letter_id=int(letter_id),
                    evidence_type=evidence_type)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return get_memory(memory_id)


def _set_memory_disabled_conn(conn, memory: dict, disabled: int,
                              actor: str = "user",
                              reason: str | None = None) -> None:
    """Disable/enable is control state, not a fact revision
    (定稿 §2.1): append a memory_control_events row and update the
    memories.disabled cache in the caller's transaction.
    Re-enabling restores the original revision untouched."""
    previous = int(memory.get("disabled") or 0)
    if previous == disabled:
        return
    now = _now_iso()
    conn.execute(
        "INSERT INTO memory_control_events (memory_id, device_id,"
        " character_id, action, recorded_at, actor, reason,"
        " previous_state, new_state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (memory["id"], memory["device_id"], memory["character_id"],
         "disable" if disabled else "enable", now, actor, reason,
         previous, disabled))
    conn.execute(
        "UPDATE memories SET disabled = ?, updated_at = ? WHERE id = ?",
        (disabled, now, memory["id"]))
    if disabled:
        # Batch 4 (定稿 §4): disabling clears embedding + anchor
        # in the same transaction; re-enabling restores the
        # original revision and backfill re-embeds.
        if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'memory_embeddings'").fetchone():
            conn.execute(
                "DELETE FROM memory_embeddings WHERE memory_id = ?",
                (memory["id"],))
        _set_anchor_conn(conn, memory["id"], memory["device_id"],
                         memory["character_id"], 0,
                         reason="lifecycle_disabled")


def update_memory(row_id: int, fields: dict) -> dict | None:
    """Legacy update entry point, revision-backed: fact changes
    (kind/text/emotion/importance via the API) append a revision;
    disabled toggles write control events; operational fields
    (recall_count/last_recalled_at/faded, and importance when
    flagged _operational by fading) update the cache only."""
    allowed = {"kind", "text", "importance", "emotion", "recall_count",
               "last_recalled_at", "faded", "disabled"}
    operational = bool(fields.get("_operational"))
    sets = {k: v for k, v in fields.items() if k in allowed}
    if "kind" in sets and sets["kind"] not in MEMORY_KINDS:
        raise ValueError(f"unknown memory kind: {sets['kind']}")
    if not sets:
        return get_memory(row_id)
    fact_fields = {}
    for key in ("kind", "text", "emotion"):
        if key in sets:
            fact_fields[key] = sets.pop(key)
    if "importance" in sets and not operational:
        fact_fields["importance"] = normalize_importance(
            sets.pop("importance"))
    disabled = sets.pop("disabled", None)
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            memory = conn.execute(
                "SELECT * FROM memories WHERE id = ?",
                (row_id,)).fetchone()
            if memory is None:
                conn.execute("ROLLBACK")
                return None
            memory = dict(memory)
            if fact_fields:
                current = _ensure_current_revision(conn, memory)
                merged = {f: current.get(f) for f in _REVISION_FIELDS}
                merged["text"] = decrypt_or_keep(current["text"])
                merged.update(fact_fields)
                new_revision_id = _insert_revision(
                    conn, memory_id=row_id,
                    device_id=memory["device_id"],
                    character_id=memory["character_id"], fields=merged,
                    expected_current_revision_id=current["revision_id"],
                    change_reason="user_edit")
                _inherit_memory_sources_conn(
                    conn, memory_id=row_id,
                    from_revision_id=current["revision_id"],
                    to_revision_id=new_revision_id)
            if sets:
                if "importance" in sets:
                    sets["importance"] = normalize_importance(
                        sets["importance"])
                sets["updated_at"] = _now_iso()
                sql = ("UPDATE memories SET "
                       + ", ".join(f"{k} = ?" for k in sets)
                       + " WHERE id = ?")
                conn.execute(sql, (*sets.values(), row_id))
            if disabled is not None:
                memory = dict(conn.execute(
                    "SELECT * FROM memories WHERE id = ?",
                    (row_id,)).fetchone())
                _set_memory_disabled_conn(
                    conn, memory, 1 if disabled else 0)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return get_memory(row_id)


def touch_memories(device_id: str, character_id: str, memory_ids: list[int],
                   cited_ids: list[int] | None = None,
                   letter_id: int | None = None) -> None:
    """Register that memories were injected into a reply context.

    Injection alone does NOT raise importance (that saturated every
    injected memory to 1.0 within a few letters). When the caller
    knows which memories the generated reply actually cited
    (cited_ids), cited ones gain a small bump capped at 0.95 and
    injected-but-uncited ones decay slightly, so ranking keeps
    rotating instead of freezing on the oldest top set. Each
    injection also lands a memory_usage audit row (定稿 §2.4:
    claimed != validated; injection never auto-raises importance
    beyond the cited-only bump above)."""
    if not memory_ids:
        return
    now = _now_iso()
    cited = set(cited_ids or [])
    with connect() as conn:
        # Composite FK: a usage row may only reference this
        # tenant's letter; a foreign/stale letter_id degrades to
        # NULL instead of failing the whole recall registration.
        if letter_id is not None and conn.execute(
                "SELECT 1 FROM letters WHERE id = ?"
                " AND device_id = ? AND character_id = ?",
                (letter_id, device_id, character_id)).fetchone() \
                is None:
            letter_id = None
        for rank, mid in enumerate(memory_ids):
            if cited_ids is None:
                bump = ""
            elif mid in cited:
                bump = ", importance = MIN(0.95, importance + 0.02)"
            else:
                bump = ", importance = MAX(0.1, importance - 0.005)"
            cur = conn.execute(
                "UPDATE memories SET recall_count = recall_count + 1,"
                f" last_recalled_at = ?{bump},"
                " updated_at = ? WHERE id = ? AND device_id = ? AND character_id = ?",
                (now, now, mid, device_id, character_id),
            )
            if cur.rowcount:
                rev = conn.execute(
                    "SELECT m.current_revision_id, r.confidence,"
                    " r.status FROM memories m LEFT JOIN"
                    " memory_revisions r"
                    " ON r.revision_id = m.current_revision_id"
                    " WHERE m.id = ?", (mid,)).fetchone()
                conn.execute(
                    "INSERT INTO memory_usage (letter_id, memory_id,"
                    " device_id, character_id, revision_id,"
                    " injected_at, injection_rank, confidence_at_use,"
                    " status_at_use, claimed_usage)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (letter_id, mid, device_id, character_id,
                     rev[0] if rev else None, now, rank,
                     rev[1] if rev else None,
                     rev[2] if rev else None,
                     None if cited_ids is None
                     else (1 if mid in cited else 0)))


def set_memory_anchor(device_id: str, character_id: str,
                      memory_id: int, anchor: bool,
                      reason: str | None = None) -> bool:
    """Anchor is independent injection-control state (定稿 §2.1):
    it never rides revisions. Changes are logged to
    memory_anchor_events (定稿 §4)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT id FROM memories WHERE id = ? AND device_id = ?"
            " AND character_id = ?",
            (memory_id, device_id, character_id)).fetchone()
        if row is None:
            return False
        _set_anchor_conn(conn, memory_id, device_id, character_id,
                         1 if anchor else 0, reason=reason)
    return True


ANCHOR_MAX = 5
ANCHOR_KINDS = ("profile", "milestone")


def anchor_eligible(memory: dict, today: str | None = None) -> bool:
    """Anchor lifecycle gate (定稿 §4): high-confidence, active,
    unexpired, undisputed profile/milestone facts only."""
    if memory.get("kind") not in ANCHOR_KINDS:
        return False
    if memory.get("confidence") != "high":
        return False
    if (memory.get("status") or "active") != "active":
        return False
    if memory.get("disabled") or memory.get("faded"):
        return False
    valid_until = memory.get("valid_until")
    if valid_until and str(valid_until)[:10] < (
            today or date.today().isoformat()):
        return False
    return True


def refresh_anchors(device_id: str, character_id: str) -> list[int]:
    """Recompute anchor residence for one pair: top ANCHOR_MAX
    eligible facts by importance, then most recently confirmed
    (updated_at). Fewer than the cap qualify -> fewer anchors;
    weak facts are never promoted to fill the quota. Changes are
    logged. Returns the anchored memory ids."""
    pool = list_memories(device_id, character_id, include_faded=True,
                         include_disabled=True, include_inactive=True,
                         limit=None)
    candidates = [m for m in pool if anchor_eligible(m)]
    # Stable two-key pass: recency first, then importance.
    candidates.sort(key=lambda m: str(m.get("updated_at") or ""),
                    reverse=True)
    candidates.sort(key=lambda m: -float(m.get("importance") or 0))
    chosen = {m["id"] for m in candidates[:ANCHOR_MAX]}
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for m in pool:
                want = 1 if m["id"] in chosen else 0
                if int(m.get("anchor") or 0) != want:
                    _set_anchor_conn(
                        conn, m["id"], device_id, character_id, want,
                        reason="auto_refresh" if want
                        else "lifecycle_refresh")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return sorted(chosen)



def refresh_all_anchors(limit_pairs: int = 200) -> dict:
    """Scheduler pass: refresh anchors for pairs that hold any
    profile/milestone memory (bounded)."""
    with connect() as conn:
        pairs = conn.execute(
            "SELECT DISTINCT device_id, character_id FROM memories"
            " WHERE kind IN ('profile', 'milestone') LIMIT ?",
            (max(1, int(limit_pairs)),)).fetchall()
    anchored = 0
    for device_id, character_id in pairs:
        anchored += len(refresh_anchors(device_id, character_id))
    return {"pairs": len(pairs), "anchored": anchored}


# ---- user memory management (scoped to the owning device) ----

def get_memory_for_device(device_id: str, memory_id: int) -> dict | None:
    """One memory only if it belongs to this device (else None, so
    the API answers 404 without leaking other users' memory ids)."""
    with connect() as conn:
        row = conn.execute(
            _MEMORY_SELECT + " WHERE m.id = ? AND m.device_id = ?",
            (memory_id, device_id)).fetchone()
    return _decrypt_row(dict(row)) if row else None


def update_memory_for_device(device_id: str, memory_id: int,
                             fields: dict) -> dict | None:
    if get_memory_for_device(device_id, memory_id) is None:
        return None
    return update_memory(memory_id, fields)


def _erase_tombstone_target(record: dict) -> None:
    """Tombstone erase callback: idempotent main-DB erasure for a
    committed deletion (memory or letter)."""
    target_type = record.get("target_type")
    if target_type == "account":
        # Backup anti-resurrection replay (Play batch B): erase
        # the restored account before serving. Lazy import:
        # account_deletion imports this module.
        from . import account_deletion as _account_deletion
        _account_deletion.erase_account_record(record)
        return
    target_id = record.get("target_id") or record.get("memory_id")
    if target_id is None:
        return
    if target_type == "letter":
        _erase_letter_and_reevaluate(int(target_id))
    else:
        with connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _erase_memory_conn(conn, int(target_id))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise


def _isolate_tombstone_target(record: dict) -> None:
    """Pending (uncommitted) deletion: quarantine the target AND
    everything derived from it, without claiming success
    (dual-review P0-1 + derived-isolation): the target's
    content_eligibility is tightened to pending/deletion_pending
    immediately — a letter whose independent domain is
    unreachable (503) or whose startup recovery cannot commit
    must stop entering context/distillation at once, not stay
    eligible until the tombstone lands. Lineage descendants
    (distilled memories, persona summary) and, for a letter,
    memories citing it as evidence are likewise marked pending;
    memories are additionally disabled. An ineligible (crisis)
    record is never loosened to pending. When the deletion later
    commits, _erase_letter_and_reevaluate restores derived
    memories that were only deletion-pending (the summary stays
    pending/source_deleted until republished); a committed
    memory deletion invalidates its descendants outright."""
    target_type = record.get("target_type")
    if target_type == "account":
        from . import account_deletion as _account_deletion
        _account_deletion.isolate_account_record(record)
        return
    if target_type not in ("memory", "letter"):
        return
    target_id = record.get("target_id") or record.get("memory_id")
    if target_id is None:
        return
    target_id = int(target_id)
    from . import eligibility as _eligibility
    _eligibility.ensure_tables()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _mark_deletion_pending_conn(
                conn, str(target_id), target_type)
            derived = _lineage_descendants_conn(
                conn, str(target_id), target_type)
            if target_type == "letter":
                # Evidence-citing memories may have no lineage
                # edge (legacy/direct creation): isolate them and
                # their descendants too.
                seen = {(str(target_id), target_type), *derived}
                for r in conn.execute(
                        "SELECT DISTINCT ms.memory_id"
                        " FROM memory_sources ms"
                        " JOIN memories m ON m.id = ms.memory_id"
                        " WHERE ms.source_letter_id = ?"
                        " AND (m.current_revision_id IS NULL"
                        "      OR ms.revision_id ="
                        "          m.current_revision_id)",
                        (target_id,)).fetchall():
                    key = (str(r[0]), "memory")
                    if key not in seen:
                        seen.add(key)
                        derived.append(key)
                        for sub in _lineage_descendants_conn(
                                conn, key[0], "memory"):
                            if sub not in seen:
                                seen.add(sub)
                                derived.append(sub)
            for did, dtype in derived:
                _mark_deletion_pending_conn(conn, did, dtype)
            if target_type == "memory":
                memory = conn.execute(
                    "SELECT * FROM memories WHERE id = ?",
                    (target_id,)).fetchone()
                if memory is not None:
                    _set_memory_disabled_conn(
                        conn, dict(memory), 1, actor="system",
                        reason="deletion_pending")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def delete_memory_for_device(device_id: str, memory_id: int) -> bool:
    """User deletion via the tombstone protocol (定稿 §2.5):
    high-water dual confirmation -> local intent -> independent
    tombstone + commit-manifest publish -> mirror -> erase.
    Returns False only when the memory is not this device's.
    Raises tombstones.DeletionNotCommitted when the independent
    domain cannot confirm (memory isolated, NOT deleted, success
    must not be reported)."""
    memory = get_memory_for_device(device_id, memory_id)
    if memory is None:
        return False
    from . import tombstones as _tombstones
    _tombstones.delete_target(
        target_type="memory", target_id=memory_id,
        device_id=device_id, character_id=memory["character_id"],
        erase=_erase_tombstone_target,
        isolate=_isolate_tombstone_target)
    return True


def memory_disabled_all(device_id: str, character_id: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT disabled_all FROM memory_settings"
            " WHERE device_id = ? AND character_id = ?",
            (device_id, character_id)).fetchone()
    return bool(row and row[0])


def set_memory_disabled_all(device_id: str, character_id: str,
                            disabled: bool) -> bool:
    with connect() as conn:
        conn.execute(
            "INSERT INTO memory_settings (device_id, character_id, disabled_all, updated_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(device_id, character_id) DO UPDATE SET"
            " disabled_all = excluded.disabled_all, updated_at = excluded.updated_at",
            (device_id, character_id, 1 if disabled else 0, _now_iso()))
    return disabled


def memory_embedding_enabled(device_id: str,
                             character_id: str) -> bool:
    with connect() as conn:
        if not conn.execute(
                "SELECT 1 FROM pragma_table_info('memory_settings')"
                " WHERE name = 'embedding_enabled'").fetchone():
            return True
        row = conn.execute(
            "SELECT embedding_enabled FROM memory_settings"
            " WHERE device_id = ? AND character_id = ?",
            (device_id, character_id)).fetchone()
    return True if row is None else bool(row[0])


def set_memory_embedding_enabled(device_id: str, character_id: str,
                                 enabled: bool,
                                 keep_existing: bool = False) -> bool:
    """User cloud-embedding switch (定稿 §4). Turning it off stops
    new requests, recall goes keyword-only, and stored vectors
    are deleted by default in the SAME transaction as the switch
    write (dual-review P1: a split transaction left a window
    where an in-flight backfill could resurrect deleted vectors;
    the backfill writeback gate re-checks the switch under
    BEGIN IMMEDIATE, so the two serialise). keep_existing=True
    is the explicit retain choice: rows are kept only so
    re-enabling need not recompute them — they are NOT used for
    recall while off (no local query model)."""
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO memory_settings (device_id,"
                " character_id, disabled_all, embedding_enabled,"
                " updated_at) VALUES (?, ?, 0, ?, ?)"
                " ON CONFLICT(device_id, character_id) DO UPDATE SET"
                " embedding_enabled = excluded.embedding_enabled,"
                " updated_at = excluded.updated_at",
                (device_id, character_id, 1 if enabled else 0,
                 _now_iso()))
            if not enabled and not keep_existing and conn.execute(
                    "SELECT 1 FROM sqlite_master"
                    " WHERE type = 'table'"
                    " AND name = 'memory_embeddings'").fetchone():
                conn.execute(
                    "DELETE FROM memory_embeddings"
                    " WHERE device_id = ? AND character_id = ?",
                    (device_id, character_id))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return enabled


def delete_memory(row_id: int) -> bool:
    """Used only by consolidation dedupe (exact duplicates). This is
    dedupe of a duplicate memory row, NOT a user deletion: no
    tombstone commitment is made (see _erase_memory_conn)."""
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            erased = _erase_memory_conn(conn, row_id)
            conn.execute("COMMIT")
            return erased
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def _memory_exists(device_id: str, character_id: str, kind: str, text: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM memories WHERE device_id = ? AND character_id = ? AND kind = ? AND text = ?",
            (device_id, character_id, kind, text),
        ).fetchone()
    return row is not None


# ---- conflict arbitration + correction proposals (定稿 §2.3/§3.3) ----

def find_slot_memories(device_id: str, character_id: str,
                       entity: str, fact_key: str) -> list[dict]:
    """Active current memories occupying one (entity, fact_key)
    slot for this tenant."""
    with connect() as conn:
        rows = conn.execute(
            _MEMORY_SELECT
            + " WHERE m.device_id = ? AND m.character_id = ?"
              " AND COALESCE(r.entity, 'user') = ?"
              " AND COALESCE(r.fact_key, 'other') = ?"
              " AND COALESCE(r.status, 'active') = 'active'"
              " AND m.disabled = 0",
            (device_id, character_id, entity, fact_key)).fetchall()
    return _decrypt_rows([dict(r) for r in rows])


def supersede_memory_conn(conn, memory_id: int, *,
                          superseded_by: int | None,
                          expected_current_revision_id=None,
                          change_reason: str = "superseded") -> int:
    """supersede_memory inside the caller's transaction, so the
    old fact's retirement commits or rolls back together with
    the new fact's publish (dual-review: a crash between publish
    and supersede must not leave two active single-value facts).
    Raises MemoryCASConflict when the pointer moved."""
    memory = conn.execute(
        "SELECT * FROM memories WHERE id = ?",
        (memory_id,)).fetchone()
    if memory is None:
        raise KeyError(f"memory {memory_id} not found")
    memory = dict(memory)
    current = _ensure_current_revision(conn, memory)
    merged = {f: current.get(f) for f in _REVISION_FIELDS}
    merged["text"] = decrypt_or_keep(current["text"])
    merged["status"] = "superseded"
    merged["superseded_by"] = superseded_by
    expected = expected_current_revision_id
    if expected is None:
        expected = current["revision_id"]
    revision_id = _insert_revision(
        conn, memory_id=memory_id, device_id=memory["device_id"],
        character_id=memory["character_id"], fields=merged,
        expected_current_revision_id=expected,
        change_reason=change_reason)
    _inherit_memory_sources_conn(
        conn, memory_id=memory_id,
        from_revision_id=current["revision_id"],
        to_revision_id=revision_id)
    return revision_id


def supersede_memory(memory_id: int, *, superseded_by: int | None,
                     expected_current_revision_id=None,
                     change_reason: str = "superseded") -> dict:
    """Append a superseded-status revision to the old fact. The
    old revision itself is never rewritten."""
    return append_memory_revision(
        memory_id,
        {"status": "superseded", "superseded_by": superseded_by},
        expected_current_revision_id=expected_current_revision_id,
        change_reason=change_reason)


def recover_supersede_state() -> dict:
    """Startup recovery for a crash mid-supersede (dual-review):
    idempotently converge single-value slots to exactly one
    active fact — among ELIGIBLE facts only.

    Two or more enabled, effectively-eligible active facts in
    one (tenant, entity, single-value fact_key) slot: the
    deterministic winner (latest valid_from, then latest
    system_from, then highest id) stays active; the rest are
    superseded by it in one transaction. Re-running is a no-op.
    A pending / ineligible / deletion-pending / never-evaluated
    fact neither wins nor is retired here: it has not passed the
    publish gate, so it must not displace a live eligible fact,
    and retiring it is the publish path's job once it becomes
    eligible.

    There is deliberately NO revive branch: a superseded fact
    whose successor row is gone is NOT restored to active. A
    missing successor is indistinguishable, from the row alone,
    between "the new fact never landed" and "the user formally
    deleted the new fact" (tombstone erasure) — reviving would
    resurrect a stale fact against the user's deletion intent.
    Publish + supersede commit atomically (content_writer), so
    a half-finished supersede cannot strand the slot either.
    Multi-value slots are never touched."""
    result = {"superseded": 0, "restored": 0}
    from . import eligibility as _eligibility
    _eligibility.ensure_tables()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                _MEMORY_SELECT
                + " WHERE COALESCE(r.fact_key, 'other') IN ("
                + ",".join("?" * len(SINGLE_VALUE_FACT_KEYS)) + ")"
                " AND m.disabled = 0",
                tuple(sorted(SINGLE_VALUE_FACT_KEYS))).fetchall()
            slots: dict[tuple, list[dict]] = {}
            for row in rows:
                m = dict(row)
                if (m.get("status") or "active") != "active":
                    continue
                if _eligibility.effective_eligibility_conn(
                        conn, m["id"], "memory") != "eligible":
                    continue
                key = (m["device_id"], m["character_id"],
                       m.get("entity") or "user",
                       m.get("fact_key") or "other")
                slots.setdefault(key, []).append(m)

            def _rank(m: dict):
                return (m.get("valid_from") or "",
                        m.get("system_from") or m.get("created_at")
                        or "", m["id"])

            for active in slots.values():
                if len(active) <= 1:
                    continue
                winner = max(active, key=_rank)
                for old in active:
                    if old["id"] == winner["id"]:
                        continue
                    supersede_memory_conn(
                        conn, old["id"],
                        superseded_by=winner["id"],
                        expected_current_revision_id=old.get(
                            "current_revision_id"),
                        change_reason="supersede_recovery")
                    result["superseded"] += 1
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return result


def apply_correction_proposals(
        device_id: str, character_id: str, proposals: list[dict],
        *, trigger_letter_ids: list[int] | None = None,
        expected_revisions: dict[int, int] | None = None,
        source_run_id: str | None = None,
        source_letter_ids: list[int] | None = None,
        snapshot: dict | None = None,
        expected_input_revisions: dict[int, int | None] | None = None,
        ) -> dict:
    """Correction-proposal transaction (定稿 §3.3 + dual-review
    P0-2): the model only proposes; everything that decides
    whether a correction may land happens inside ONE
    BEGIN IMMEDIATE transaction:

    - source validation: when source_letter_ids is given (the
      production distillation path — ALL source letters, user
      and AI, not only the user evidence letters), every source
      letter must still be effectively eligible with the exact
      eligibility_version captured in the generation snapshot,
      and every input memory's current_revision_id must still
      equal the prompt-stage revision (expected_input_revisions).
      Any mismatch rolls the WHOLE batch back and returns
      publish_failed=1 so the job stays pending — a correction
      distilled from a since-invalidated letter or stale memory
      never lands, and no lineage edge is written for it.
    - per proposal: target tenant check, prompt-stage CAS
      (expected_revisions is what the prompt showed, never
      re-read at apply time; a target absent from a supplied
      expected_revisions map is a CAS mismatch), inactive
      (superseded/historical/resolved) targets are never
      resurrected, and multi-value subject consistency (below).
      Missing/foreign/inactive/subject-mismatched targets log
      correction_pending, CAS conflicts log disputed; the rest
      still commit. Every outcome lands in correction_log
      (attempted_target_memory_id audits missing/foreign ids
      that the FK-checked target column cannot hold).
    - lineage edges (target <- every source letter) and the
      corrected text's eligibility evaluation are written in
      this same transaction, ONLY for proposals that actually
      applied — never after the fact, never error-swallowed,
      never for CAS-conflicted proposals.

    Multi-value subject rule: the effective fact_key decides.
    Multi-value requires a subject: a supplied subject_label /
    subject_id must resolve to the target's existing subject
    (a correction may not silently re-attribute a fact to a
    different subject), or fill it in when the target has none;
    no subject at all -> correction_pending. A subject supplied
    for a single-value fact is inconsistent -> correction_pending;
    transitioning multi -> single clears the subject."""
    counts = {"applied": 0, "pending": 0, "publish_failed": 0,
              "applied_revisions": {}}
    now = _now_iso()
    from . import eligibility as _eligibility
    _eligibility.ensure_tables()

    def _log(conn, proposal, result, target_id, attempted_id,
             new_revision_id=None):
        conn.execute(
            "INSERT INTO correction_log (device_id, character_id,"
            " target_memory_id, attempted_target_memory_id,"
            " new_revision_id, trigger_letter_ids, correction_type,"
            " result, user_confirmed, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (device_id, character_id, target_id, attempted_id,
             new_revision_id,
             json.dumps(trigger_letter_ids or []),
             proposal.get("correction_type"), result,
             1 if result == "applied" else 0, now))

    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if source_letter_ids is not None:
                sources = [(int(lid), _eligibility.TYPE_LETTER)
                           for lid in source_letter_ids]
                # Source letters must be this tenant's and still
                # match the generation snapshot exactly.
                for lid, _ in sources:
                    if conn.execute(
                            "SELECT 1 FROM letters WHERE id = ?"
                            " AND device_id = ?"
                            " AND character_id = ?",
                            (lid, device_id,
                             character_id)).fetchone() is None:
                        conn.execute("ROLLBACK")
                        counts["publish_failed"] = 1
                        return counts
                if not _eligibility.validate_sources_conn(
                        conn, sources, snapshot):
                    conn.execute("ROLLBACK")
                    counts["publish_failed"] = 1
                    return counts
            if expected_input_revisions and not \
                    _eligibility.validate_memory_revisions_conn(
                        conn, expected_input_revisions):
                conn.execute("ROLLBACK")
                counts["publish_failed"] = 1
                return counts
            if source_letter_ids is not None \
                    and expected_input_revisions:
                # Correction targets themselves must still be
                # eligible at their snapshot version (a target
                # deletion-pending/invalidated mid-generation
                # must not be corrected back to life).
                targets = {
                    (int(p["target_memory_id"]),
                     _eligibility.TYPE_MEMORY)
                    for p in proposals
                    if isinstance(p.get("target_memory_id"), int)
                    and p["target_memory_id"]
                    in expected_input_revisions}
                if targets and not \
                        _eligibility.validate_sources_conn(
                            conn, sorted(targets), snapshot):
                    conn.execute("ROLLBACK")
                    counts["publish_failed"] = 1
                    return counts
            for proposal in proposals:
                target_id = proposal.get("target_memory_id")
                attempted_id = target_id if isinstance(
                    target_id, int) and not isinstance(
                    target_id, bool) and target_id > 0 else None
                memory = None
                if attempted_id is not None:
                    row = conn.execute(
                        "SELECT * FROM memories WHERE id = ?"
                        " AND device_id = ? AND character_id = ?",
                        (attempted_id, device_id,
                         character_id)).fetchone()
                    memory = dict(row) if row else None
                if memory is None or not str(
                        proposal.get("text") or "").strip():
                    _log(conn, proposal, "correction_pending",
                         None, attempted_id)
                    counts["pending"] += 1
                    continue
                target_id = attempted_id
                current = _ensure_current_revision(conn, memory)
                if (current.get("status") or "active") \
                        in _INACTIVE_STATUSES:
                    # Never resurrect a retired fact by correction.
                    _log(conn, proposal, "correction_pending",
                         target_id, attempted_id)
                    counts["pending"] += 1
                    continue
                if expected_revisions is not None \
                        and target_id not in expected_revisions:
                    # Not shown at prompt stage (or its prompt
                    # revision is unknown): CAS cannot be proven.
                    _log(conn, proposal, "disputed",
                         target_id, attempted_id)
                    counts["pending"] += 1
                    continue
                expected = (expected_revisions or {}).get(
                    target_id, current["revision_id"])
                merged = {f: current.get(f) for f in _REVISION_FIELDS}
                merged["text"] = str(proposal["text"]).strip()
                if proposal.get("kind"):
                    merged["kind"] = proposal["kind"]
                for key in ("entity", "fact_key", "valid_from",
                            "valid_to", "valid_until", "event_time",
                            "time_precision"):
                    if proposal.get(key) is not None:
                        merged[key] = proposal[key]
                # --- multi-value subject consistency ---
                subject_ok = True
                supplied_subject_id = None
                if proposal.get("subject_id") is not None:
                    sid = proposal["subject_id"]
                    if isinstance(sid, int) \
                            and not isinstance(sid, bool) and sid > 0 \
                            and conn.execute(
                                "SELECT 1 FROM memory_subjects"
                                " WHERE subject_id = ?"
                                " AND device_id = ?"
                                " AND character_id = ?"
                                " AND deleted_at IS NULL",
                                (sid, device_id,
                                 character_id)).fetchone():
                        supplied_subject_id = sid
                    else:
                        subject_ok = False
                elif proposal.get("subject_label"):
                    supplied_subject_id = _get_or_create_subject(
                        conn, device_id, character_id,
                        proposal["subject_label"])
                if merged.get("fact_key") in MULTI_VALUE_FACT_KEYS:
                    if supplied_subject_id is not None:
                        if current.get("subject_id") is not None \
                                and supplied_subject_id \
                                != current["subject_id"]:
                            subject_ok = False
                        else:
                            merged["subject_id"] = supplied_subject_id
                    elif current.get("subject_id") is None:
                        subject_ok = False
                else:
                    if supplied_subject_id is not None:
                        subject_ok = False
                    merged["subject_id"] = None
                if not subject_ok:
                    _log(conn, proposal, "correction_pending",
                         target_id, attempted_id)
                    counts["pending"] += 1
                    continue
                merged["confidence"] = "high"
                merged["status"] = "active"
                merged["superseded_by"] = None
                merged["update_reason"] = (
                    proposal.get("correction_type") or "correction")
                try:
                    # Savepoint so a CAS failure disputes only this
                    # proposal, not the whole transaction.
                    conn.execute("SAVEPOINT correction_proposal")
                    revision_id = _insert_revision(
                        conn, memory_id=target_id,
                        device_id=device_id,
                        character_id=character_id, fields=merged,
                        expected_current_revision_id=expected,
                        change_reason="correction",
                        source_run_id=source_run_id)
                    # Evidence (user letters) + lineage (ALL
                    # source letters) + corrected-text evaluation,
                    # same transaction, applied targets only.
                    for letter_id in (trigger_letter_ids or []):
                        _add_memory_source(
                            conn, memory_id=target_id,
                            revision_id=revision_id,
                            device_id=device_id,
                            character_id=character_id,
                            letter_id=int(letter_id),
                            evidence_type="correction")
                    for lid in (source_letter_ids or []):
                        _eligibility.add_lineage_edge_conn(
                            conn, target_id,
                            _eligibility.TYPE_MEMORY, int(lid),
                            _eligibility.TYPE_LETTER)
                    _eligibility.evaluate_text_conn(
                        conn, target_id, _eligibility.TYPE_MEMORY,
                        merged["text"])
                    conn.execute("RELEASE correction_proposal")
                except MemoryCASConflict:
                    conn.execute(
                        "ROLLBACK TO correction_proposal")
                    conn.execute("RELEASE correction_proposal")
                    _log(conn, proposal, "disputed",
                         target_id, attempted_id)
                    counts["pending"] += 1
                    continue
                except _eligibility.LineageCycleError:
                    # Provenance cannot be recorded: roll the
                    # whole batch back, job stays pending.
                    conn.execute("ROLLBACK")
                    counts.update(applied=0, pending=0,
                                  publish_failed=1,
                                  applied_revisions={})
                    return counts
                _log(conn, proposal, "applied", target_id,
                     attempted_id, new_revision_id=revision_id)
                counts["applied_revisions"][target_id] = revision_id
                conn.execute(
                    "UPDATE memory_usage SET user_corrected = 1"
                    " WHERE memory_id = ?", (target_id,))
                counts["applied"] += 1
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return counts


# ---- deleting a source letter: evidence re-evaluation (§2.1b) ----

def _reevaluate_confidence(current: dict,
                           remaining: list[dict]) -> tuple[str, str]:
    """Deterministic re-evaluation from remaining independent
    evidence (distinct source letters). Correction evidence keeps
    high; >=2 distinct letters keep the current confidence; one
    letter caps at medium; none left cannot be reliably
    re-evaluated -> low + disputed (conservative, 定稿 §2.1b)."""
    confidence = current.get("confidence") or "medium"
    status = current.get("status") or "active"
    if status in _INACTIVE_STATUSES:
        # Dual-review P0-3: a retired fact is never resurrected
        # by evidence removal (no flip back to disputed/active).
        return confidence, status
    if any(r["evidence_type"] == "correction" for r in remaining):
        return "high", ("active" if status == "disputed" else status)
    distinct = {r["source_letter_id"] for r in remaining}
    if len(distinct) >= 2:
        return confidence, status
    if len(distinct) == 1:
        if confidence == "high":
            confidence = "medium"
        return confidence, status
    return "low", "disputed"


def _deletion_restore_candidates_conn(
        conn, restore_ids: set,
        deleted_letter_id: int | None = None) -> set:
    """Subset of deletion_pending memories that may actually be
    restored by THIS letter's committed deletion.

    The generic pending/deletion_pending marker does not say
    WHICH deletion request isolated the memory, so restoring on
    the marker alone lets one committed deletion lift another
    still-uncommitted deletion's quarantine (cross-request
    restore). Recompute instead: a candidate restores only when
    every remaining evidence letter (memory_sources, the deleted
    letter excluded — its rows are already gone) and every
    lineage source (the deleted letter's edges excluded — they
    are cut below) is effectively eligible. Any pending /
    ineligible / missing-record source blocks the restore; the
    memory stays deletion_pending until that source's deletion
    commits or its eligibility is explicitly restored and
    reevaluate_deletion_pending_memories re-runs this check. Only
    evidence bound to the memory's CURRENT revision counts: a
    historical revision's evidence is audit history, not a live
    dependency of the current fact (a NULL current pointer is the
    legacy fallback and keeps every evidence row in scope). A
    lineage source
    that is itself a candidate must be restorable first
    (fixpoint), so a descendant never restores ahead of a
    blocked ancestor."""
    from . import eligibility as _eligibility
    candidates = set()
    for mid in restore_ids:
        record = conn.execute(
            "SELECT eligibility, reason_code"
            " FROM content_eligibility WHERE source_id = ?"
            " AND source_type = 'memory'", (mid,)).fetchone()
        if record is None or record[0] != "pending" \
                or record[1] != "deletion_pending":
            continue
        if conn.execute(
                "SELECT 1 FROM memories WHERE id = ?",
                (int(mid),)).fetchone() is None:
            continue
        candidates.add(mid)

    def sources_clear(mid: str, restorable: set) -> bool:
        for (evidence_letter_id,) in conn.execute(
                "SELECT DISTINCT ms.source_letter_id"
                " FROM memory_sources ms"
                " JOIN memories m ON m.id = ms.memory_id"
                " WHERE ms.memory_id = ?"
                " AND (m.current_revision_id IS NULL"
                "      OR ms.revision_id ="
                "          m.current_revision_id)",
                (int(mid),)).fetchall():
            if int(evidence_letter_id) == deleted_letter_id:
                continue
            if _eligibility.effective_eligibility_conn(
                    conn, str(evidence_letter_id), "letter") \
                    != _eligibility.ELIGIBLE:
                return False
        for source_id, source_type in conn.execute(
                "SELECT source_id, source_type FROM content_lineage"
                " WHERE derived_id = ? AND derived_type = 'memory'",
                (mid,)).fetchall():
            if source_type == "letter" \
                    and source_id == str(deleted_letter_id):
                continue
            if source_type == "memory" and source_id in candidates:
                if source_id not in restorable:
                    return False
                continue
            if _eligibility.effective_eligibility_conn(
                    conn, source_id, source_type) \
                    != _eligibility.ELIGIBLE:
                return False
        return True

    restorable: set = set()
    changed = True
    while changed:
        changed = False
        for mid in sorted(candidates - restorable):
            if sources_clear(mid, restorable):
                restorable.add(mid)
                changed = True
    return restorable


def _restore_deletion_pending_memories_conn(
        conn, restore_ids: set | None = None,
        deleted_letter_id: int | None = None,
        reason_code: str = "deletion_pending_reevaluated") -> list[str]:
    """Restore deletion_pending memories whose remaining sources
    are all effectively eligible, inside the caller's transaction.

    With restore_ids=None every deletion_pending memory is a
    candidate (the recovery entry point after a source's
    eligibility is restored without a deletion event). Only
    pending/deletion_pending records are ever touched — crisis
    ineligible and other-reason pending records are never loosened
    here. Restored memories are re-scanned for crisis text in the
    same transaction (evaluate_text_conn tightens + cascades), so
    a crisis-text ancestor cannot leave descendants injectable.
    Idempotent: a second run finds no deletion_pending candidates
    it can restore and changes nothing. Returns restored ids."""
    from . import eligibility as _eligibility
    if restore_ids is None:
        restore_ids = {str(r[0]) for r in conn.execute(
            "SELECT source_id FROM content_eligibility"
            " WHERE source_type = 'memory'"
            " AND eligibility = 'pending'"
            " AND reason_code = 'deletion_pending'").fetchall()}
    restored = []
    now = _now_iso()
    for mid in sorted(_deletion_restore_candidates_conn(
            conn, restore_ids, deleted_letter_id)):
        conn.execute(
            "UPDATE content_eligibility"
            " SET eligibility = 'eligible', reason_code = ?,"
            " eligibility_version = eligibility_version + 1,"
            " evaluated_at = ?"
            " WHERE source_id = ? AND source_type = 'memory'"
            " AND eligibility = 'pending'"
            " AND reason_code = 'deletion_pending'",
            (reason_code, now, mid))
        memory_row = conn.execute(
            _MEMORY_SELECT + " WHERE m.id = ?",
            (int(mid),)).fetchone()
        if memory_row is not None:
            _eligibility.evaluate_text_conn(
                conn, mid, "memory",
                decrypt_or_keep(memory_row["text"] or ""))
        restored.append(mid)
    return restored


def reevaluate_deletion_pending_memories_conn(conn) -> list[str]:
    """Conn-level recovery entry (caller owns the transaction):
    re-evaluate every deletion_pending memory after a source's
    eligibility changed. See
    _restore_deletion_pending_memories_conn."""
    return _restore_deletion_pending_memories_conn(conn)


def reevaluate_deletion_pending_memories() -> list[str]:
    """Reliable recovery entry point: a memory isolated as
    deletion_pending must not depend on a later deletion event to
    come back — when a blocking source's eligibility is restored
    (explicit set_eligibility, publish, startup, scheduler pass),
    this re-runs the remaining-source check for every
    deletion_pending memory in one BEGIN IMMEDIATE transaction
    (fixpoint over candidate lineage, current-revision evidence
    only) and restores those whose sources are all effectively
    eligible. Idempotent."""
    from . import eligibility as _eligibility
    _eligibility.ensure_tables()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            restored = reevaluate_deletion_pending_memories_conn(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return restored


def _erase_letter_and_reevaluate(letter_id: int) -> dict:
    """Erase one letter and re-evaluate affected current memories
    in ONE application-layer transaction (定稿 §2.1b, reviewer
    assertion: never rely on ON DELETE CASCADE alone):

    1. explicitly find affected current memories (memory_sources
       evidence from this letter, plus lineage-derived memories
       with no evidence rows);
    2. delete the evidence rows for this letter;
    3. re-evaluate each affected current memory from its remaining
       evidence; a change appends an evidence_removed revision
       (copying fact fields, carrying the remaining evidence
       forward) and CAS-moves the pointer — same transaction;
    4. cut lineage edges from the letter; a persona summary
       derived from it is marked pending (not injected) until the
       next consolidation republishes;
    5. delete the letter row. Historical revisions are untouched.
    Idempotent: a missing letter is a no-op."""
    result = {"letter_deleted": False, "affected": 0,
              "revised": 0, "unchanged": 0}
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            letter = conn.execute(
                "SELECT * FROM letters WHERE id = ?",
                (letter_id,)).fetchone()
            if letter is None:
                conn.execute("COMMIT")
                return result
            letter = dict(letter)
            # Only memories whose CURRENT revision cites this
            # letter are re-evaluated; historical-revision evidence
            # rows are deleted below as audit cleanup but do not
            # make the current fact depend on the letter.
            affected_ids = [int(r[0]) for r in conn.execute(
                "SELECT DISTINCT ms.memory_id FROM memory_sources ms"
                " JOIN memories m ON m.id = ms.memory_id"
                " WHERE ms.source_letter_id = ?"
                " AND (m.current_revision_id IS NULL"
                "      OR ms.revision_id ="
                "          m.current_revision_id)",
                (letter_id,)).fetchall()]
            for r in conn.execute(
                    "SELECT derived_id FROM content_lineage"
                    " WHERE source_id = ? AND source_type = 'letter'"
                    " AND derived_type = 'memory'",
                    (str(letter_id),)).fetchall():
                try:
                    mid = int(r[0])
                except (TypeError, ValueError):
                    continue
                if mid not in affected_ids:
                    affected_ids.append(mid)
            summary_derived = conn.execute(
                "SELECT derived_id FROM content_lineage"
                " WHERE source_id = ? AND source_type = 'letter'"
                " AND derived_type = 'persona_summary'",
                (str(letter_id),)).fetchall()
            # Derived objects isolated as deletion_pending while
            # the tombstone was uncommitted: memories are
            # restored below once re-evaluation has run (their
            # remaining evidence decides confidence/status); the
            # summary stays pending until republished.
            derived_descendants = _lineage_descendants_conn(
                conn, str(letter_id), "letter")
            # Restore traversal must be symmetric with the
            # isolation traversal (_isolate_tombstone_target):
            # a memory citing this letter only via memory_sources
            # (no lineage edge) had ITS lineage descendants
            # isolated too, so they must be restored here as
            # well — otherwise they stay deletion_pending
            # forever (dual-review P1-1).
            _seen_derived = set(derived_descendants)
            for _mid in affected_ids:
                for _sub in _lineage_descendants_conn(
                        conn, str(_mid), "memory"):
                    if _sub not in _seen_derived:
                        _seen_derived.add(_sub)
                        derived_descendants.append(_sub)
            # Evidence deletion first (explicit, same transaction).
            conn.execute(
                "DELETE FROM memory_sources"
                " WHERE source_letter_id = ?", (letter_id,))
            for memory_id in affected_ids:
                memory = conn.execute(
                    "SELECT * FROM memories WHERE id = ?",
                    (memory_id,)).fetchone()
                if memory is None:
                    continue
                memory = dict(memory)
                if memory["device_id"] != letter["device_id"] \
                        or memory["character_id"] \
                        != letter["character_id"]:
                    continue
                result["affected"] += 1
                current = _ensure_current_revision(conn, memory)
                if (current.get("status") or "active") \
                        in _INACTIVE_STATUSES:
                    # Retired facts keep their status exactly;
                    # evidence rows for this letter are already
                    # deleted above, no revision is minted.
                    result["unchanged"] += 1
                    continue
                remaining = [dict(r) for r in conn.execute(
                    "SELECT * FROM memory_sources"
                    " WHERE revision_id = ?",
                    (current["revision_id"],)).fetchall()]
                new_confidence, new_status = _reevaluate_confidence(
                    current, remaining)
                if new_confidence == current["confidence"] \
                        and new_status == current["status"]:
                    result["unchanged"] += 1
                    continue
                merged = {f: current.get(f)
                          for f in _REVISION_FIELDS}
                merged["text"] = decrypt_or_keep(current["text"])
                merged["confidence"] = new_confidence
                merged["status"] = new_status
                revision_id = _insert_revision(
                    conn, memory_id=memory_id,
                    device_id=memory["device_id"],
                    character_id=memory["character_id"],
                    fields=merged,
                    expected_current_revision_id=current["revision_id"],
                    change_reason="evidence_removed")
                for evidence in remaining:
                    _add_memory_source(
                        conn, memory_id=memory_id,
                        revision_id=revision_id,
                        device_id=memory["device_id"],
                        character_id=memory["character_id"],
                        letter_id=evidence["source_letter_id"],
                        evidence_type=evidence["evidence_type"])
                result["revised"] += 1
            now = _now_iso()
            restore_ids = {str(mid) for mid in affected_ids}
            restore_ids.update(
                did for did, dtype in derived_descendants
                if dtype == "memory")
            # Only memories whose remaining evidence/lineage
            # sources are all effectively eligible restore here;
            # a memory also isolated by another still-uncommitted
            # deletion stays deletion_pending (cross-request
            # restore guard).
            _restore_deletion_pending_memories_conn(
                conn, restore_ids, letter_id,
                reason_code="source_deleted_reevaluated")
            for (summary_id,) in summary_derived:
                existing = conn.execute(
                    "SELECT eligibility FROM content_eligibility"
                    " WHERE source_id = ?"
                    " AND source_type = 'persona_summary'",
                    (summary_id,)).fetchone()
                if existing is not None \
                        and existing[0] == "ineligible":
                    continue  # never loosen a crisis record
                conn.execute(
                    "INSERT INTO content_eligibility (source_id,"
                    " source_type, risk_class, eligibility,"
                    " reason_code, policy_version,"
                    " eligibility_version, evaluated_at)"
                    " VALUES (?, 'persona_summary', 'unknown',"
                    " 'pending', 'source_deleted', 1, 1, ?)"
                    " ON CONFLICT(source_id, source_type) DO UPDATE"
                    " SET eligibility = 'pending',"
                    " reason_code = 'source_deleted',"
                    " eligibility_version ="
                    "  content_eligibility.eligibility_version + 1,"
                    " evaluated_at = excluded.evaluated_at",
                    (summary_id, now))
            conn.execute(
                "DELETE FROM content_lineage WHERE source_id = ?"
                " AND source_type = 'letter'", (str(letter_id),))
            conn.execute(
                "DELETE FROM content_eligibility WHERE source_id = ?"
                " AND source_type = 'letter'", (str(letter_id),))
            conn.execute(
                "UPDATE enclosed_photos SET letter_id = NULL"
                " WHERE letter_id = ?", (letter_id,))
            if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table'"
                    " AND name='interaction_events'").fetchone():
                conn.execute(
                    "DELETE FROM interaction_events WHERE letter_id = ?",
                    (letter_id,))
            # Composite FK: usage audit rows survive the letter
            # with the pointer NULLed, never block the erasure.
            conn.execute(
                "UPDATE memory_usage SET letter_id = NULL"
                " WHERE letter_id = ?", (letter_id,))
            # Single-letter deletion also clears semantic-review
            # retry state (same transaction; table may be absent
            # on a pre-Batch-3 DB that never ran init_db schema).
            if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table'"
                    " AND name='review_attempts'").fetchone():
                conn.execute(
                    "DELETE FROM review_attempts WHERE letter_id = ?",
                    (letter_id,))
            if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table'"
                    " AND name='crisis_intent_verdicts'").fetchone():
                conn.execute(
                    "DELETE FROM crisis_intent_verdicts"
                    " WHERE letter_id = ?", (letter_id,))
            conn.execute("DELETE FROM letters WHERE id = ?",
                         (letter_id,))
            result["letter_deleted"] = True
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return result


def delete_letter_for_device(device_id: str, letter_id: int) -> bool:
    """User deletes one of their letters: tombstone protocol
    first (a restored backup must not resurrect it), then the
    evidence re-evaluation transaction. False when the letter is
    not this device's; DeletionNotCommitted when the independent
    domain cannot confirm."""
    with connect() as conn:
        row = conn.execute(
            "SELECT character_id FROM letters WHERE id = ?"
            " AND device_id = ?", (letter_id, device_id)).fetchone()
    if row is None:
        return False
    from . import tombstones as _tombstones
    _tombstones.delete_target(
        target_type="letter", target_id=letter_id,
        device_id=device_id, character_id=row[0],
        erase=_erase_tombstone_target,
        isolate=_isolate_tombstone_target)
    return True


# ---- persona (per device x character) ----

# Batch 5 (定稿 §6): `pride` was a dead float field and is deleted;
# personality is the five discrete tags in app/personality.py.
# `warmth` remains only as a coarse familiarity-adjacent tone
# scalar for backward compatibility — emotion and cadence drive
# the actual per-letter tone in context.py.
DEFAULT_TRAITS: dict[str, float] = {"warmth": 0.5}

_PERSONA_COLUMNS = (
    "device_id, character_id, relationship_stage, summary, summary_source,"
    " traits, interaction_count, relationship_depth,"
    " interaction_familiarity, cadence_state, cadence_gap_days,"
    " last_interaction_at, summary_version, created_at, updated_at")


def _decode_persona(row: dict) -> dict:
    row["summary"] = decrypt_or_keep(row.get("summary") or "")
    try:
        traits = json.loads(row.get("traits") or "{}")
        if not isinstance(traits, dict):
            traits = {}
    except ValueError:
        traits = {}
    merged = dict(DEFAULT_TRAITS)
    for k, v in traits.items():
        if k not in DEFAULT_TRAITS:
            continue  # pride and any other dead float fields drop here
        try:
            merged[k] = max(0.0, min(1.0, float(v)))
        except (TypeError, ValueError):
            continue
    row["traits"] = merged
    row.setdefault("relationship_depth", 0)
    row.setdefault("interaction_familiarity", 0.2)
    row.setdefault("cadence_state", "active")
    row.setdefault("cadence_gap_days", None)
    row.setdefault("last_interaction_at", None)
    row.setdefault("summary_version", 0)
    return row


def _ensure_persona_conn(conn, device_id: str, character_id: str) -> None:
    now = _now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO persona (device_id, character_id,"
        " relationship_stage, summary, traits, interaction_count,"
        " created_at, updated_at) VALUES (?, ?, '初识', '', ?, 0, ?, ?)",
        (device_id, character_id,
         json.dumps(DEFAULT_TRAITS, ensure_ascii=False), now, now))


def get_persona(device_id: str, character_id: str) -> dict:
    with connect() as conn:
        _ensure_persona_conn(conn, device_id, character_id)
        row = conn.execute(
            f"SELECT {_PERSONA_COLUMNS} FROM persona"
            " WHERE device_id = ? AND character_id = ?",
            (device_id, character_id),
        ).fetchone()
    return _decode_persona(dict(row))


def write_persona_summary_conn(conn, device_id: str, character_id: str,
                               summary: str, summary_source: str,
                               sources=None,
                               change_reason: str = "") -> int:
    """Write a persona summary + archive its version, atomically in
    the caller's transaction (定稿 §6: summary 版本与 diff 留档,
    可回滚). Returns the version number. An unchanged summary
    mints no version. ``sources`` is the lineage source snapshot
    [(source_id, source_type), ...] this text derived from, or
    None when provenance was not recorded (legacy backfill) —
    rollback refuses None snapshots fail-closed. An empty list is
    NOT provenance (小伟 Batch5 P1-2): it normalises to None."""
    _ensure_persona_conn(conn, device_id, character_id)
    row = conn.execute(
        "SELECT summary, summary_source, summary_version FROM persona"
        " WHERE device_id = ? AND character_id = ?",
        (device_id, character_id)).fetchone()
    old_text = decrypt_or_keep(row["summary"] or "")
    old_version = int(row["summary_version"] or 0)
    summary = summary or ""
    if summary == old_text and summary_source == (row["summary_source"] or ""):
        return old_version
    if not summary and not old_text:
        conn.execute(
            "UPDATE persona SET summary_source = ?, updated_at = ?"
            " WHERE device_id = ? AND character_id = ?",
            (summary_source, _now_iso(), device_id, character_id))
        return old_version
    max_row = conn.execute(
        "SELECT COALESCE(MAX(version_no), 0) FROM persona_summary_versions"
        " WHERE device_id = ? AND character_id = ?",
        (device_id, character_id)).fetchone()
    version = max(old_version, int(max_row[0] or 0)) + 1
    diff = "\n".join(difflib.unified_diff(
        old_text.splitlines(), summary.splitlines(),
        fromfile=f"summary v{old_version}", tofile=f"summary v{version}",
        lineterm=""))
    conn.execute(
        "INSERT INTO persona_summary_versions (device_id, character_id,"
        " version_no, summary, summary_source, diff, sources_json,"
        " change_reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (device_id, character_id, version, encrypt_text(summary),
         summary_source, encrypt_text(diff),
         json.dumps([[str(a), str(b)] for a, b in sources])
         if sources else "null",
         change_reason, _now_iso()))
    conn.execute(
        "UPDATE persona SET summary = ?, summary_source = ?,"
        " summary_version = ?, updated_at = ?"
        " WHERE device_id = ? AND character_id = ?",
        (encrypt_text(summary), summary_source, version, _now_iso(),
         device_id, character_id))
    return version


def list_persona_summary_versions(device_id: str,
                                  character_id: str) -> list[dict]:
    """Archived summary versions, oldest first, bodies decrypted.
    Operator/rollback use only — never injected into context."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT version_no, summary, summary_source, diff,"
            " sources_json, change_reason, created_at"
            " FROM persona_summary_versions"
            " WHERE device_id = ? AND character_id = ?"
            " ORDER BY version_no",
            (device_id, character_id)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["summary"] = decrypt_or_keep(d["summary"] or "")
        d["diff"] = decrypt_or_keep(d["diff"] or "")
        try:
            d["sources"] = json.loads(d.pop("sources_json") or "null")
        except ValueError:
            d["sources"] = None
        out.append(d)
    return out


def update_persona(device_id: str, character_id: str, fields: dict) -> dict:
    get_persona(device_id, character_id)
    allowed = {"relationship_stage", "summary_source", "traits",
               "interaction_count", "relationship_depth",
               "interaction_familiarity", "cadence_state",
               "cadence_gap_days", "last_interaction_at"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if "traits" in sets:
        traits = {k: v for k, v in (sets["traits"] or {}).items()
                  if k in DEFAULT_TRAITS}
        merged = dict(DEFAULT_TRAITS)
        merged.update(traits)
        sets["traits"] = json.dumps(
            {k: max(0.0, min(1.0, float(v))) for k, v in merged.items()},
            ensure_ascii=False,
        )
    if "interaction_familiarity" in sets:
        sets["interaction_familiarity"] = max(
            0.0, min(1.0, float(sets["interaction_familiarity"])))
    if "cadence_state" in sets and sets["cadence_state"] not in (
            "active", "quiet", "dormant"):
        raise ValueError(f"invalid cadence_state: {sets['cadence_state']!r}")
    summary = fields.get("summary")
    if summary is None and not sets:
        return get_persona(device_id, character_id)
    # Summary provenance: only an explicit summary_sources counts.
    # No auto-snapshot of current lineage (小伟 Batch5 P1-2): a
    # direct write that does not state its sources has UNKNOWN
    # provenance (None), never [] and never the previous version's
    # edges — either would let rollback resurrect content whose
    # real sources were never recorded.
    sources = fields.get("summary_sources") or None
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if summary is not None:
                write_persona_summary_conn(
                    conn, device_id, character_id, summary,
                    fields.get("summary_source")
                    or get_persona_source_conn(conn, device_id, character_id),
                    sources=sources,
                    change_reason=str(fields.get("summary_change_reason") or ""))
                sets.pop("summary_source", None)
            if sets:
                sets["updated_at"] = _now_iso()
                sql = ("UPDATE persona SET "
                       + ", ".join(f"{k} = ?" for k in sets)
                       + " WHERE device_id = ? AND character_id = ?")
                conn.execute(sql, (*sets.values(), device_id, character_id))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return get_persona(device_id, character_id)


def get_persona_source_conn(conn, device_id: str, character_id: str) -> str:
    row = conn.execute(
        "SELECT summary_source FROM persona"
        " WHERE device_id = ? AND character_id = ?",
        (device_id, character_id)).fetchone()
    return (row["summary_source"] or "") if row else ""


# ---- consolidation runs ----

def get_consolidation_last_run(device_id: str, character_id: str) -> str | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT last_run_at FROM consolidation_runs WHERE device_id = ? AND character_id = ?",
            (device_id, character_id),
        ).fetchone()
    return row["last_run_at"] if row else None


def set_consolidation_last_run(device_id: str, character_id: str, when: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO consolidation_runs (device_id, character_id, last_run_at) VALUES (?, ?, ?)"
            " ON CONFLICT(device_id, character_id) DO UPDATE SET last_run_at = excluded.last_run_at",
            (device_id, character_id, when),
        )


# ---- consolidation pending queue + applied ledger (Batch 1 / L) ----
# A job that fails strict schema validation twice is queued in
# consolidation_pending (no pseudo memories, no persona update); a
# job that applied successfully is recorded in consolidation_applied
# so a replay with the same idempotency key is a no-op. Neither
# table stores letter text or raw model output in plaintext — source
# ids, version stamps, the output hash and the (value-free) error
# reason, plus (publish-failure path only) the schema-validated
# result encrypted at rest for deterministic retry.

def _consolidation_job_row(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    try:
        d["source_letter_ids"] = json.loads(d["source_letter_ids"])
    except (ValueError, TypeError):
        d["source_letter_ids"] = []
    enc = d.pop("validated_result_enc", None)
    d["validated_result"] = None
    # Distinguish "no stored result" (schema-failed job: retry
    # regenerates) from "stored result undecryptable" (retry
    # must fail closed, never silently regenerate). Strict
    # decrypt only: a plaintext/tampered payload is not a
    # validated result.
    d["validated_result_state"] = "none"
    if enc:
        try:
            parsed = json.loads(decrypt_text(enc))
            if not isinstance(parsed, dict):
                raise ValueError("validated result is not an object")
            d["validated_result"] = parsed
            d["validated_result_state"] = "ok"
        except Exception:  # noqa: BLE001 — any failure is fail-closed
            d["validated_result"] = None
            d["validated_result_state"] = "decrypt_failed"
    return d


def record_consolidation_pending(
    *, job_id: str, idempotency_key: str, device_id: str,
    character_id: str, source_letter_ids: list[int],
    extractor_version: str, prompt_version: str, schema_version: str,
    result_hash: str, error_reason: str,
    validated_result: dict | None = None,
) -> dict:
    """Queue (or re-queue) a failed consolidation job. Same
    idempotency key => same row, attempts + 1, latest hash/error.
    validated_result (schema-validated payload + its result hash)
    is stored ENCRYPTED so a retry can re-apply the exact same
    result without re-calling the LLM (review round 3 P1-1:
    regeneration is non-deterministic and (kind,text) dedupe
    cannot recognise semantic duplicates). A re-queue without a
    validated result keeps the previously stored one."""
    now = _now_iso()
    validated_enc = (encrypt_text(json.dumps(
        validated_result, ensure_ascii=False))
        if validated_result is not None else None)
    with connect() as conn:
        conn.execute(
            "INSERT INTO consolidation_pending (job_id, idempotency_key,"
            " device_id, character_id, source_letter_ids,"
            " extractor_version, prompt_version, schema_version,"
            " result_hash, validated_result_enc, error_reason,"
            " attempts, status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'pending', ?, ?)"
            " ON CONFLICT(idempotency_key) DO UPDATE SET"
            " result_hash = excluded.result_hash,"
            " validated_result_enc = COALESCE("
            "excluded.validated_result_enc,"
            " consolidation_pending.validated_result_enc),"
            " error_reason = excluded.error_reason,"
            " attempts = consolidation_pending.attempts + 1,"
            " status = 'pending', updated_at = excluded.updated_at",
            (job_id, idempotency_key, device_id, character_id,
             json.dumps([int(i) for i in source_letter_ids]),
             extractor_version, prompt_version, schema_version,
             result_hash, validated_enc, error_reason[:2000],
             now, now),
        )
    return get_consolidation_pending(idempotency_key)


def get_consolidation_pending(idempotency_key: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM consolidation_pending WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
    return _consolidation_job_row(row)


def list_consolidation_pending(device_id: str | None = None,
                               character_id: str | None = None,
                               limit: int | None = None,
                               max_attempts: int | None = None,
                               ) -> list[dict]:
    q = "SELECT * FROM consolidation_pending WHERE status = 'pending'"
    params: list = []
    if device_id is not None:
        q += " AND device_id = ?"
        params.append(device_id)
    if character_id is not None:
        q += " AND character_id = ?"
        params.append(character_id)
    if max_attempts is not None:
        # Filter capped dead-letter rows in SQL BEFORE the limit,
        # so they cannot head-of-line block newer pending rows.
        q += " AND attempts < ?"
        params.append(int(max_attempts))
    q += " ORDER BY id"
    if limit is not None:
        q += " LIMIT ?"
        params.append(max(0, int(limit)))
    with connect() as conn:
        rows = conn.execute(q, params).fetchall()
    return [_consolidation_job_row(r) for r in rows]


def count_consolidation_pending_capped(max_attempts: int) -> int:
    """Pending rows at/over the attempts cap (dead-letter,
    visible but not retried) — for consumer skipped counts."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM consolidation_pending"
            " WHERE status = 'pending' AND attempts >= ?",
            (int(max_attempts),)).fetchone()
    return int(row[0]) if row else 0


def resolve_consolidation_pending(idempotency_key: str) -> bool:
    """Drop the pending row once the same job finally applies."""
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM consolidation_pending WHERE idempotency_key = ?",
            (idempotency_key,),
        )
        return cur.rowcount > 0


def get_consolidation_applied(idempotency_key: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM consolidation_applied WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
    return _consolidation_job_row(row)


def record_consolidation_applied(
    *, job_id: str, idempotency_key: str, device_id: str,
    character_id: str, source_letter_ids: list[int],
    extractor_version: str, prompt_version: str, schema_version: str,
    result_hash: str, memories_added: int,
) -> bool:
    """Record a successfully applied job. Returns False when the
    key was already recorded (replay — caller must not re-apply)."""
    with connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO consolidation_applied"
            " (idempotency_key, job_id, device_id, character_id,"
            "  source_letter_ids, extractor_version, prompt_version,"
            "  schema_version, result_hash, memories_added, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (idempotency_key, job_id, device_id, character_id,
             json.dumps([int(i) for i in source_letter_ids]),
             extractor_version, prompt_version, schema_version,
             result_hash, int(memories_added), _now_iso()),
        )
        return cur.rowcount > 0


def count_account_user_letters(device_id: str) -> int:
    with connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM letters WHERE device_id = ?"
            " AND direction = 'user'", (device_id,)).fetchone()[0]


def events_since(device_id: str, character_id: str, since: str | None) -> dict:
    """Recent letters for consolidation (decrypted in memory only).
    Never returned by any API.

    Batch 2 / §3.1 去截断: whole letters enter distillation — the
    old 300-Hanzi / 600-English-character excerpt permanently lost
    the turn that slow letters put in paragraph 3-4. A single user
    letter is capped at 2000 chars by the API, so whole-letter
    input is bounded; multi-letter backlogs are segmented per
    letter in the consolidation prompt / job grouping
    (evolution._structured_consolidation), never truncated."""
    since = since or "0000-00-00 00:00:00"
    with connect() as conn:
        letters = [
            dict(r) for r in conn.execute(
                # Delivered exchange only: an in-transit user letter
                # (reply not yet delivered) never enters memory
                # distillation.
                "SELECT id, direction, text, created_at FROM letters"
                " WHERE device_id = ? AND character_id = ?"
                " AND created_at >= ?"
                " AND NOT (direction = 'user' AND status = 'in_transit')"
                " ORDER BY id",
                (device_id, character_id, since),
            ).fetchall()
        ]
    letters = _decrypt_rows(letters)
    return {"letters": letters}


# ---- archive tickets + expedite quota ----

ARCHIVE_TICKET_CAP = 2
ARCHIVE_TICKET_PERIOD_DAYS = 30


def _entitlement_row(conn, device_id: str) -> dict:
    conn.execute(
        "INSERT OR IGNORE INTO entitlement_state"
        " (device_id, archive_tickets, ticket_anchor_at,"
        " ticket_anchor_last_seen_at, expedite_month,"
        " expedite_used, updated_at) VALUES (?, 0, NULL, ?, NULL, 0, ?)",
        (device_id, _now_iso(), _now_iso()))
    return dict(conn.execute(
        "SELECT * FROM entitlement_state WHERE device_id = ?",
        (device_id,)).fetchone())


def _shift_anchor_for_coverage_gap(conn, device_id: str,
                                   anchor, now, last_seen=None):
    """No-sighting gap guard: freeze-on-sighting cannot see a lapse
    nobody observed (member -> lapse 90d with no calls -> resubscribe
    looks identical to continuous membership in entitlement_state).
    The subscriptions table can: each row's coverage starts at
    max(created_at, period_started_at) — period_started_at is the
    current continuous segment's start, reset when the SAME row
    resubscribes after a lapse (same token / original transaction
    updated in place), kept across continuous renewals. Chain those
    coverage intervals backwards (2d grace); the chain start bounds
    the anchor. Shift the anchor forward by the uncovered gap,
    preserving pre-lapse partial progress; continuous coverage
    shifts nothing. No subscription rows = no evidence of a lapse,
    anchor unchanged."""
    if anchor is None:
        return anchor
    rows = []
    for r in conn.execute(
            "SELECT created_at, expires_at, period_started_at"
            " FROM subscriptions"
            " WHERE device_id = ? AND tier = 'member'"
            # Only entitled rows are coverage evidence: an
            # expired/refunded/on_hold row must not bridge a gap.
            " AND status IN ('active', 'grace', 'canceled')",
            (device_id,)).fetchall():
        created = _parse_dt(r["created_at"])
        expires = _parse_dt(r["expires_at"])
        period = _parse_dt(dict(r).get("period_started_at"))
        if created is not None and expires is not None:
            # Coverage start: max(chain row creation, segment start).
            start = max(created, period) if period else created
            rows.append((start, expires))
    current = [c for c, e in rows if e > now]
    if not current:
        return anchor
    start = min(current)
    # Chain backwards over rows whose coverage reaches the current
    # start (2d grace for renewal timing): continuous membership.
    changed = True
    while changed:
        changed = False
        for cov_start, expires in rows:
            if cov_start < start and expires >= start - _COVERAGE_GRACE:
                start = cov_start
                changed = True
    if anchor >= start:
        return anchor
    prev_ends = [e for c, e in rows if e < start - _COVERAGE_GRACE]
    if prev_ends and anchor <= max(prev_ends):
        # Anchor predates the lapse: shift by the uncovered gap so
        # only member time counts, partial progress preserved.
        return anchor + (start - max(prev_ends))
    # No prior row ends before the chain start, yet the anchor
    # predates it: the current row itself was resurrected in place
    # (period_started_at reset past the anchor), or the anchor sits
    # inside the gap after freeze sightings. Either way member time
    # stopped at the last sighting; shift by the time from there to
    # the coverage start, preserving progress up to last_seen. A
    # sighting at/after the coverage start means this segment was
    # already accounted for — never shift twice.
    freeze_point = max(anchor, last_seen) if last_seen else anchor
    if freeze_point >= start:
        return anchor
    return anchor + (start - freeze_point)


def _accrue_archive_tickets(conn, device_id: str, plan: str) -> dict:
    """Member: +1 archive ticket per 30 days of membership, hold
    at most 2. Anchor starts at first member sighting; while full
    the anchor resets so tickets cannot bank beyond the cap.
    Premium redeems archive unlimited and does not accrue; earned
    tickets are kept across downgrade. Free does not accrue.

    Non-member time FREEZES accrual (Xiaowei P1): every sighting
    while free/premium shifts the anchor forward by the time since
    the last sighting, preserving partial member progress without
    letting a long downgrade bank tickets on rejoin."""
    row = _entitlement_row(conn, device_id)
    now = datetime.now(timezone.utc)
    anchor = _parse_dt(row.get("ticket_anchor_at"))
    last_seen = _parse_dt(row.get("ticket_anchor_last_seen_at"))
    tickets = int(row["archive_tickets"])
    if plan != "member":
        if anchor is not None:
            if last_seen is not None and now > last_seen:
                anchor = anchor + (now - last_seen)
            elif last_seen is None:
                # No sighting baseline (pre-freeze row): restart the
                # clock rather than bank unknown non-member time.
                anchor = now
        conn.execute(
            "UPDATE entitlement_state SET ticket_anchor_at = ?,"
            " ticket_anchor_last_seen_at = ?, updated_at = ?"
            " WHERE device_id = ?",
            (anchor.isoformat() if anchor else None,
             now.isoformat(), _now_iso(), device_id))
        return _entitlement_row(conn, device_id)
    anchor = _shift_anchor_for_coverage_gap(
        conn, device_id, anchor, now, last_seen)
    if anchor is None:
        # First ticket immediately on becoming a member, then
        # +1 every 30 days (cap 2).
        anchor = now
        tickets = max(tickets, 1)
    elif tickets >= ARCHIVE_TICKET_CAP:
        anchor = now
    else:
        gained = int((now - anchor).total_seconds()
                     // (ARCHIVE_TICKET_PERIOD_DAYS * 86400))
        if gained > 0:
            tickets = min(ARCHIVE_TICKET_CAP, tickets + gained)
            anchor = (now if tickets >= ARCHIVE_TICKET_CAP else
                      anchor + timedelta(
                          days=ARCHIVE_TICKET_PERIOD_DAYS * gained))
    conn.execute(
        "UPDATE entitlement_state SET archive_tickets = ?,"
        " ticket_anchor_at = ?, ticket_anchor_last_seen_at = ?,"
        " updated_at = ? WHERE device_id = ?",
        (tickets, anchor.isoformat(), now.isoformat(),
         _now_iso(), device_id))
    return _entitlement_row(conn, device_id)


def entitlement_state(device_id: str, plan: str) -> dict:
    def _read(conn):
        row = _accrue_archive_tickets(conn, device_id, plan)
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        used = int(row["expedite_used"]) if row.get(
            "expedite_month") == month else 0
        return {"archive_tickets": int(row["archive_tickets"]),
                "archive_ticket_cap": ARCHIVE_TICKET_CAP,
                "expedite_used": used, "expedite_month": month}
    return _immediate_txn(_read)


def _already_open_in_txn(conn, device_id: str, character_id: str) -> bool:
    """Existing write right for this pen pal, judged INSIDE the
    caller's write transaction (ChatGPT P1): any stored unlock row
    (points/referral/member_ticket permanent; member/premium
    choice while subscribed — spend only runs for members), a
    ready default seat, established contact, or a current/grace
    issue listing. Mirrors unlocked_character_ids + the /open
    route's current/grace arm so a concurrent winner's grant is
    seen by the loser before any ticket is spent."""
    if conn.execute(
            "SELECT 1 FROM unlocks WHERE device_id = ?"
            " AND character_id = ? LIMIT 1",
            (device_id, character_id)).fetchone():
        return True
    if conn.execute(
            "SELECT 1 FROM letters WHERE device_id = ?"
            " AND character_id = ? AND direction = 'user' LIMIT 1",
            (device_id, character_id)).fetchone():
        return True
    char = conn.execute(
        "SELECT unlocked_by_default,"
        " COALESCE(listing_status, 'ready') AS listing_status"
        " FROM characters WHERE id = ?", (character_id,)).fetchone()
    if char is None:
        return False
    if char["unlocked_by_default"] and char["listing_status"] == "ready":
        return True
    if char["listing_status"] in ("draft", "retired"):
        return False
    now = issue_now()
    for issue in conn.execute(
            "SELECT i.starts_at, i.ends_at, i.grace_until"
            " FROM issues i JOIN issue_characters ic"
            " ON ic.issue_id = i.id"
            " WHERE ic.character_id = ? AND i.status = 'published'",
            (character_id,)).fetchall():
        phase = issue_phase(dict(issue, status="published"), now)
        if phase in ("current", "grace"):
            return True
    return False


def spend_archive_ticket(device_id: str, character_id: str) -> int | None:
    """Spend 1 member archive ticket for a PERMANENT redeem.
    Returns tickets left, or None when none available. The
    already-open check is repeated INSIDE this BEGIN IMMEDIATE
    transaction: two concurrent opens of the same pen pal both
    pass the route check, but only the first spends — the second
    sees the winner's unlock row and spends nothing (and succeeds
    even with 0 tickets left)."""
    def _spend(conn):
        row = _accrue_archive_tickets(conn, device_id, "member")
        if _already_open_in_txn(conn, device_id, character_id):
            return int(row["archive_tickets"])
        if int(row["archive_tickets"]) <= 0:
            return None
        conn.execute(
            "UPDATE entitlement_state SET archive_tickets ="
            " archive_tickets - 1, updated_at = ? WHERE device_id = ?",
            (_now_iso(), device_id))
        conn.execute(
            "INSERT OR IGNORE INTO unlocks"
            " (device_id, character_id, source, created_at)"
            " VALUES (?, ?, 'member_ticket', ?)",
            (device_id, character_id, _now_iso()))
        return int(row["archive_tickets"]) - 1
    return _immediate_txn(_spend)


class ExpediteRejected(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def expedite_letter(device_id: str, letter_id: int, plan: str) -> dict:
    """Move one in-transit user letter's reply to due-now, consuming
    monthly quota atomically. Quota comes from the ONE tier table
    (membership.tier_for) keyed by the entitled plan — callers do
    not pass a second quota that could drift. Only the EARLIEST
    in-transit letter to that pen pal may be expedited, so a later
    letter never leapfrogs an unread earlier one. Crisis letters
    are already due-now / templated and never consume quota;
    account-first and already due/expedited letters are refused
    without consuming."""
    from .membership import tier_for
    quota = int(tier_for(plan)["expedite_per_month"])
    def _exp(conn):
        row = conn.execute(
            "SELECT * FROM letters WHERE id = ? AND device_id = ?"
            " AND direction = 'user'", (letter_id, device_id)).fetchone()
        if row is None:
            raise ExpediteRejected("letter_not_found", "letter not found")
        if row["status"] != "in_transit":
            raise ExpediteRejected(
                "letter_not_in_transit", "letter is not in transit")
        if row["expedited_at"]:
            raise ExpediteRejected(
                "letter_already_expedited", "letter already expedited")
        earlier = conn.execute(
            "SELECT 1 FROM letters WHERE device_id = ?"
            " AND character_id = ? AND direction = 'user'"
            " AND status = 'in_transit' AND id < ? LIMIT 1",
            (device_id, row["character_id"], letter_id)).fetchone()
        if earlier is not None:
            raise ExpediteRejected(
                "letter_not_earliest_in_transit",
                "only the earliest in-transit letter to this pen pal"
                " can be expedited")
        due = _parse_dt(row["reply_due_at"])
        now = datetime.now(timezone.utc)
        if due is not None and due <= now:
            raise ExpediteRejected(
                "letter_already_due", "reply is already due")
        # Crisis verdicts: never expedite/consume; crisis path is
        # already immediate and must not be bypassed or charged.
        verdict = conn.execute(
            "SELECT verdict FROM crisis_intent_verdicts"
            " WHERE letter_id = ?", (letter_id,)).fetchone()
        if verdict and verdict["verdict"] == "crisis":
            raise ExpediteRejected(
                "crisis_letter_not_expeditable",
                "crisis replies are already immediate")
        # Historical in-transit letters may predate verdicts (and
        # the due=now crisis fast path): a keyword hit without a
        # persisted HARMLESS verdict is fail-closed here, so quota
        # is never burned on a letter the scheduler will template.
        # The route adjudicates first (assess_letter persists the
        # verdict), so a genuinely harmless letter arrives with
        # verdict='harmless' and expedites normally.
        if not verdict or verdict["verdict"] != "harmless":
            from . import crisis as _crisis
            text = decrypt_or_keep(row["text"] or "")
            if _crisis.crisis_class(text) != "none":
                raise ExpediteRejected(
                    "crisis_letter_not_expeditable",
                    "crisis replies are already immediate")
        state = _entitlement_row(conn, device_id)
        month = now.strftime("%Y-%m")
        used = int(state["expedite_used"]) if state.get(
            "expedite_month") == month else 0
        if quota <= 0 or used >= quota:
            raise ExpediteRejected(
                "expedite_quota_exceeded",
                "monthly expedite quota used up")
        conn.execute(
            "UPDATE entitlement_state SET expedite_month = ?,"
            " expedite_used = ?, updated_at = ? WHERE device_id = ?",
            (month, used + 1, _now_iso(), device_id))
        conn.execute(
            "UPDATE letters SET reply_due_at = ?, expedited_at = ?"
            " WHERE id = ? AND status = 'in_transit'"
            " AND expedited_at IS NULL",
            (now.isoformat(), now.isoformat(), letter_id))
        return {"letter_id": letter_id, "expedite_used": used + 1,
                "expedite_remaining": quota - used - 1,
                "reply_due_at": now.isoformat()}
    return _immediate_txn(_exp)


# ---- per-letter processing lease (duplicate-generation guard) ----

PROCESSING_LEASE_SECONDS = 1800


def claim_letter_processing(device_id: str, letter_id: int) -> str | None:
    """Atomically lease one in-transit letter for reply processing.

    Scheduler and manual process-due can both see the same due
    letter; only the lease winner may adjudicate/generate/review
    it, so model calls are never duplicated (claim_and_create_reply
    already prevented duplicate REPLIES, not duplicate generation).
    Returns the lease token, or None when another processor holds
    an unexpired lease. A crashed holder's lease expires after
    PROCESSING_LEASE_SECONDS and the letter becomes claimable
    again — no letter is stranded."""
    token = secrets.token_hex(16)
    now = datetime.now(timezone.utc)
    until = (now + timedelta(seconds=PROCESSING_LEASE_SECONDS)).isoformat()
    with connect() as conn:
        cur = conn.execute(
            "UPDATE letters SET processing_lease_until = ?,"
            " processing_lease_token = ?"
            " WHERE id = ? AND device_id = ? AND direction = 'user'"
            " AND status = 'in_transit'"
            " AND (processing_lease_until IS NULL"
            "      OR processing_lease_until <= ?)",
            (until, token, letter_id, device_id, now.isoformat()))
        return token if cur.rowcount else None


def release_letter_processing(letter_id: int, token: str) -> None:
    """Release a processing lease (token-matched: never clear a
    successor's lease after expiry + reclaim)."""
    with connect() as conn:
        conn.execute(
            "UPDATE letters SET processing_lease_until = NULL,"
            " processing_lease_token = NULL"
            " WHERE id = ? AND processing_lease_token = ?",
            (letter_id, token))


def mark_letter_due_now(device_id: str, letter_id: int) -> bool:
    """Pull an in-transit letter's reply to due-now without
    consuming expedite quota (historical crisis letter found at
    the expedite entry: template path must not wait)."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE letters SET reply_due_at = ?"
            " WHERE id = ? AND device_id = ? AND direction = 'user'"
            " AND status = 'in_transit'",
            (_now_iso(), letter_id, device_id))
        return bool(cur.rowcount)


# ---- points / unlocks / referrals ----

POINT_RULES = {"write": 1, "read": 1, "login": 1}
# P2: points tiers cover ALL 15 locked pen pals on their own (the
# first two keep their historical 100 / 300 values; each further
# tier is +100). Referrals and membership only accelerate / bypass
# the queue — nobody is left with "coming soon" and no path.
POINTS_UNLOCK_THRESHOLDS = (
    100, 300, 400, 500, 600, 700, 800, 900,
    1000, 1100, 1200, 1300, 1400, 1500, 1600,
)
REFERRAL_MILESTONES = ((1, 1), (10, 2), (30, 3), (40, 4), (50, 5))  # (referrals, cumulative unlocks)


def referral_unlocks(referral_count: int) -> int:
    """Cumulative referral unlocks, capped at 5."""
    unlocked = 0
    for needed, count in REFERRAL_MILESTONES:
        if referral_count >= needed:
            unlocked = count
    return unlocked


def points_unlock_threshold(index: int) -> int:
    """Threshold for queue position `index` (0-based). The first 15
    keep their historical values; admin-added pen pals beyond the
    seed roster extend the queue at +100 each, so points can redeem
    every archive pen pal, not only the original 15."""
    if index < len(POINTS_UNLOCK_THRESHOLDS):
        return POINTS_UNLOCK_THRESHOLDS[index]
    return POINTS_UNLOCK_THRESHOLDS[-1] + 100 * (
        index - len(POINTS_UNLOCK_THRESHOLDS) + 1)


def points_unlock_queue() -> list[str]:
    """All non-default pen pals in points-redeem order: seed queue
    first, then admin-created pen pals by id. Draft/retired rows are
    excluded from NEW grants in evaluate_unlocks, but keep their
    queue position so thresholds never shift under existing users."""
    with connect() as conn:
        rows = [r[0] for r in conn.execute(
            "SELECT id FROM characters"
            " WHERE COALESCE(unlocked_by_default, 0) = 0 ORDER BY id")]
    if not rows:
        return list(UNLOCK_ORDER)
    queue = [cid for cid in UNLOCK_ORDER if cid in rows]
    queue += [cid for cid in rows if cid not in queue]
    return queue


def points_unlocks(points: int, queue_len: int | None = None) -> int:
    """Points unlocks: one per threshold reached."""
    if queue_len is None:
        queue_len = len(points_unlock_queue())
    n = 0
    while n < queue_len and points >= points_unlock_threshold(n):
        n += 1
        if queue_len is not None and n >= queue_len:
            break
    return n


def points_balance(device_id: str) -> int:
    with connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(points), 0) FROM point_events WHERE device_id = ?",
            (device_id,),
        ).fetchone()
    return row[0]


def list_point_events(device_id: str, limit: int = 50) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, device_id, kind, points, ref_id, date, created_at"
            " FROM point_events WHERE device_id = ? ORDER BY id DESC LIMIT ?",
            (device_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def award_point(device_id: str, kind: str, ref_id: str | None = None) -> int:
    """Award +1 point for a kind. Login is once per day; write/read are
    once per ref (letter id) — repeat calls are no-ops. Returns the
    points awarded (0 or 1)."""
    if kind not in POINT_RULES:
        raise ValueError(f"unknown point kind: {kind}")
    today = _today()
    with connect() as conn:
        if kind == "login":
            row = conn.execute(
                "SELECT 1 FROM point_events WHERE device_id = ? AND kind = 'login' AND date = ?",
                (device_id, today),
            ).fetchone()
            if row:
                return 0
        elif ref_id is not None:
            row = conn.execute(
                "SELECT 1 FROM point_events WHERE device_id = ? AND kind = ? AND ref_id = ?",
                (device_id, kind, ref_id),
            ).fetchone()
            if row:
                return 0
        conn.execute(
            "INSERT INTO point_events (device_id, kind, points, ref_id, date, created_at)"
            " VALUES (?, ?, 1, ?, ?, datetime('now'))",
            (device_id, kind, ref_id, today),
        )
    evaluate_unlocks(device_id)
    return 1


def referral_count(device_id: str) -> int:
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM referrals WHERE inviter_device_id = ? AND successful = 1",
            (device_id,),
        ).fetchone()
    return row[0]


# Prelaunch A2 anti-self-brush: at most this many NEW referral
# registrations per inviter per day (UTC date of created_at). The
# top milestone is 50 successful referrals, so 10/day still lets a
# genuinely viral inviter reach it inside a week while making
# scripted self-referral farming take days, not minutes.
REFERRAL_REGISTRATIONS_PER_DAY = 10


class ReferralRejected(ValueError):
    """A referral-registration rejection. `code` is the stable API
    error code; the API layer owns the HTTP status per code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def record_referral(inviter_device_id: str, referred_device_id: str) -> dict:
    """Record a referral (inviter claims a referred device). Success
    flips when the referred device writes its first letter (see
    mark_referral_successful). No referral UI in M0 — counters only.

    Anti-self-brush rules (prelaunch A2), checked and inserted in
    one BEGIN IMMEDIATE transaction so concurrent claims serialise:
    - the referred device must EXIST (invented device ids cannot be
      pre-registered and later "activated" by their inventor);
    - it must not already be bound to an inviter — a repeat claim by
      the SAME inviter is idempotent and returns the existing row,
      a claim by a different inviter is rejected without revealing
      who the existing inviter is;
    - it must not have written any letter yet — an established
      writer cannot be claimed retroactively, and success can only
      flip on a first letter written after registration. (Being
      email-registered is fine and is the normal flow: the referred
      user registers, the inviter records the referral, then the
      referred user writes their first letter.)
    - each inviter may register at most
      REFERRAL_REGISTRATIONS_PER_DAY new referrals per day.

    The returned row deliberately omits inviter_device_id: the old
    response echoed it, so probing a device id revealed who had
    invited them."""
    if inviter_device_id == referred_device_id:
        raise ReferralRejected("self_referral", "cannot refer yourself")

    def _record(conn) -> dict:
        if not conn.execute(
                "SELECT 1 FROM devices WHERE device_id = ?",
                (referred_device_id,)).fetchone():
            raise ReferralRejected(
                "referral_device_not_found",
                "referred device does not exist")
        existing = conn.execute(
            "SELECT id, inviter_device_id, referred_device_id,"
            " successful, created_at FROM referrals"
            " WHERE referred_device_id = ?",
            (referred_device_id,)).fetchone()
        if existing is not None:
            if existing["inviter_device_id"] == inviter_device_id:
                row = dict(existing)
                row.pop("inviter_device_id")
                return row
            raise ReferralRejected(
                "referral_already_recorded",
                "this device has already been referred")
        if conn.execute(
                "SELECT 1 FROM letters WHERE device_id = ?"
                " AND direction = 'user' LIMIT 1",
                (referred_device_id,)).fetchone():
            raise ReferralRejected(
                "referral_not_eligible",
                "this device has already written a letter and can "
                "no longer be referred")
        today_utc = datetime.now(timezone.utc).date().isoformat()
        registered_today = conn.execute(
            "SELECT COUNT(*) FROM referrals"
            " WHERE inviter_device_id = ?"
            " AND substr(created_at, 1, 10) = ?",
            (inviter_device_id, today_utc)).fetchone()[0]
        if registered_today >= REFERRAL_REGISTRATIONS_PER_DAY:
            raise ReferralRejected(
                "referral_daily_limit",
                f"referral registration limit reached "
                f"({REFERRAL_REGISTRATIONS_PER_DAY} per day)")
        cur = conn.execute(
            "INSERT INTO referrals (inviter_device_id,"
            " referred_device_id, successful, created_at)"
            " VALUES (?, ?, 0, ?)",
            (inviter_device_id, referred_device_id, _now_iso()))
        row = conn.execute(
            "SELECT id, referred_device_id, successful, created_at"
            " FROM referrals WHERE id = ?",
            (cur.lastrowid,)).fetchone()
        return dict(row)

    return _immediate_txn(_record)


_INVITE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I/L


def _new_invite_code() -> str:
    import secrets as _secrets
    raw = "".join(_secrets.choice(_INVITE_ALPHABET) for _ in range(8))
    return f"SF-{raw[:4]}-{raw[4:]}"


def get_or_create_invite_code(device_id: str) -> str:
    """The account's stable shareable invite code (created on first
    ask). Concurrent first asks serialise on the PK; losers read the
    winner's code."""
    with connect() as conn:
        row = conn.execute(
            "SELECT code FROM invite_codes WHERE device_id = ?",
            (device_id,)).fetchone()
        if row:
            return row[0]
    for _ in range(5):  # code collision retry (UNIQUE code)
        code = _new_invite_code()
        try:
            with connect() as conn:
                conn.execute(
                    "INSERT INTO invite_codes (device_id, code, created_at)"
                    " VALUES (?, ?, ?)"
                    " ON CONFLICT(device_id) DO NOTHING",
                    (device_id, code, _now_iso()))
                row = conn.execute(
                    "SELECT code FROM invite_codes WHERE device_id = ?",
                    (device_id,)).fetchone()
            return row[0]
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("could not allocate invite code")


def rotate_invite_code(device_id: str) -> str:
    """Revoke the current code and issue a fresh one."""
    for _ in range(5):
        code = _new_invite_code()
        try:
            with connect() as conn:
                conn.execute(
                    "INSERT INTO invite_codes (device_id, code, created_at)"
                    " VALUES (?, ?, ?)"
                    " ON CONFLICT(device_id) DO UPDATE SET"
                    " code = excluded.code, created_at = excluded.created_at",
                    (device_id, code, _now_iso()))
            return code
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("could not allocate invite code")


def redeem_invite_code(code: str, referred_device_id: str) -> dict:
    """A new account redeems someone's invite code. Normalises case /
    separators, resolves the inviter, then the existing referral
    rules apply unchanged (no self-referral, not already bound, no
    letter written yet, inviter daily cap). Unknown code raises
    ReferralRejected('invite_code_not_found'). The inviter id is
    never returned."""
    normalised = code.strip().upper().replace(" ", "")
    if normalised and not normalised.startswith("SF-"):
        normalised = "SF-" + normalised
    with connect() as conn:
        row = conn.execute(
            "SELECT device_id FROM invite_codes WHERE code = ?",
            (normalised,)).fetchone()
    if row is None:
        raise ReferralRejected(
            "invite_code_not_found", "invite code not found")
    return record_referral(row[0], referred_device_id)


def mark_referral_successful(referred_device_id: str) -> None:
    """A referral succeeds when the referred device writes its first
    letter. Called from the send-letter flow. A self-referral row
    (however it came to exist) can never succeed."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE referrals SET successful = 1 WHERE referred_device_id = ?"
            " AND successful = 0 AND inviter_device_id != referred_device_id",
            (referred_device_id,),
        )
        if cur.rowcount:
            row = conn.execute(
                "SELECT inviter_device_id FROM referrals WHERE referred_device_id = ?",
                (referred_device_id,),
            ).fetchone()
    if cur.rowcount and row:
        evaluate_unlocks(row["inviter_device_id"])


def evaluate_unlocks(device_id: str, grant: bool = True) -> list[str]:
    """Grant unlock rows for newly entitled characters (points queue
    order). Entitlement = points unlocks + referral unlocks
    (accelerates the same queue), capped at the queue length.
    Points/referral tickets are permanent archive redeems: they
    survive downgrade and retirement (existing ticket), unlike
    member/premium choice. Member choice / premium grants live in
    grant_member_open / unlocked_character_ids(plan=...)."""
    queue = points_unlock_queue()
    entitled_n = min(
        len(queue),
        points_unlocks(points_balance(device_id), len(queue))
        + referral_unlocks(referral_count(device_id)),
    )
    entitled = queue[:entitled_n]
    if not grant:
        # Read-only evaluation (anonymous devices): compute
        # entitlement without writing unlock rows.
        return entitled
    now = _now_iso()
    with connect() as conn:
        closed = {r[0] for r in conn.execute(
            "SELECT id FROM characters WHERE"
            " COALESCE(listing_status, 'ready') != 'ready'")}
        for cid in entitled:
            if cid in closed:
                continue  # retired/draft: no NEW points/referral ticket
            conn.execute(
                "INSERT OR IGNORE INTO unlocks (device_id, character_id, source, created_at)"
                " VALUES (?, ?, 'points_or_referral', ?)",
                (device_id, cid, now),
            )
    return entitled


def communicated_character_ids(device_id: str) -> list[str]:
    """Characters this user has actually written to. Once written to,
    a pen pal NEVER re-locks — subscription expiry only stops new
    early opens and the faster reply pace."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT character_id FROM letters"
            " WHERE device_id = ? AND direction = 'user' ORDER BY character_id",
            (device_id,),
        ).fetchall()
    return [r["character_id"] for r in rows]


def unlock_sources(device_id: str) -> dict[str, str]:
    """character_id -> grant source for stored unlock rows."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT character_id, source FROM unlocks WHERE device_id = ?",
            (device_id,),
        ).fetchall()
    return {r["character_id"]: r["source"] for r in rows}


# Member early-open by choice is a subscription benefit, not a
# one-month buyout of the whole roster (review 2026-12-21 P1):
# at most this many choice opens per rolling 30 days, and a choice
# grant only stays open after expiry if the user actually wrote
# to that pen pal (same never-relock rule as premium).
MEMBER_CHOICE_OPENS_PER_30D = 2  # legacy name; now ticket cap
CHOICE_UNLOCK_SOURCES = ("member_choice", "premium_choice")


def member_choice_opens_last_30d(device_id: str) -> int:
    # julianday() both sides: created_at is ISO-8601 with a 'T'
    # separator and offset, so a string comparison against
    # datetime('now', ...) misjudges rows on the boundary date
    # ('T' > ' ' makes any time that day look >= the cutoff).
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM unlocks WHERE device_id = ?"
            " AND source = 'member_choice'"
            " AND julianday(created_at)"
            " >= julianday('now', '-30 days')",
            (device_id,),
        ).fetchone()
    return int(row["n"])


def member_choice_remaining(device_id: str) -> int:
    """Legacy field: member archive tickets held (accrual settled)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT tier FROM subscriptions WHERE device_id = ?"
            " AND status = 'active'"
            " AND (expires_at IS NULL OR expires_at > ?)"
            " ORDER BY id DESC LIMIT 1",
            (device_id, _now_iso())).fetchone()
    plan = row[0] if row else "free"
    return entitlement_state(device_id, plan)["archive_tickets"]


def grant_member_choice_unlock(device_id: str,
                               character_id: str) -> int | None:
    """Atomically check the 30-day quota and grant a member-choice
    unlock (BEGIN IMMEDIATE: concurrent opens cannot jointly pass
    the count check and exceed the cap). Returns remaining quota
    after the grant, or None when the quota is exhausted. An
    already-granted character consumes no quota."""
    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT source FROM unlocks WHERE device_id = ?"
                " AND character_id = ?",
                (device_id, character_id)).fetchone()
            used = conn.execute(
                "SELECT COUNT(*) AS n FROM unlocks WHERE device_id = ?"
                " AND source = 'member_choice'"
                " AND julianday(created_at)"
                " >= julianday('now', '-30 days')",
                (device_id,)).fetchone()["n"]
            if existing is None and used >= MEMBER_CHOICE_OPENS_PER_30D:
                conn.execute("ROLLBACK")
                return None
            if existing is None:
                conn.execute(
                    "INSERT INTO unlocks (device_id, character_id,"
                    " source, created_at) VALUES (?, ?,"
                    " 'member_choice', ?)",
                    (device_id, character_id, _now_iso()))
                used += 1
            conn.execute("COMMIT")
            return max(0, MEMBER_CHOICE_OPENS_PER_30D - used)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def grant_unlock(device_id: str, character_id: str, source: str) -> None:
    """Record a permanent unlock grant (idempotent)."""
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO unlocks (device_id, character_id, source, created_at)"
            " VALUES (?, ?, ?, ?)",
            (device_id, character_id, source, _now_iso()),
        )


def unlocked_character_ids(device_id: str, plan: str = "free") -> list[str]:
    """Characters this device may write to: the default-unlocked set
    (6 regional reps + Ari) + granted unlock rows (points / referral
    / member choice) + anyone already written to (never re-locks) +
    — while premium — the whole roster. `plan` is the store-verified
    tier from billing.current_tier; database.py never trusts the
    devices.plan cache itself."""
    # Roster comes from the DB so admin-created pen pals count too;
    # drafts are never open, retired pen pals only stay open via a
    # contact/ticket below (premium does not resurrect them).
    with connect() as conn:
        roster = [dict(r) for r in conn.execute(
            "SELECT id, unlocked_by_default,"
            " COALESCE(listing_status, 'ready') AS listing_status"
            " FROM characters ORDER BY id").fetchall()]
    # Seed dossier order first (callers/tests rely on it), then any
    # admin-created pen pals by id.
    _order = {c["id"]: i for i, c in enumerate(CHARACTERS)}
    roster.sort(key=lambda r: (_order.get(r["id"], 999), r["id"]))
    if not roster:  # pre-seed call: fall back to the seed cast
        roster = [{"id": c["id"],
                   "unlocked_by_default": c.get("unlocked_by_default"),
                   "listing_status": "ready"} for c in CHARACTERS]
    communicated = communicated_character_ids(device_id)
    with connect() as conn:
        rows = conn.execute(
            "SELECT character_id, source FROM unlocks"
            " WHERE device_id = ? ORDER BY character_id",
            (device_id,),
        ).fetchall()
    if plan == "premium":
        ids = [r["id"] for r in roster
               if r["listing_status"] == "ready"]
        # Upgrading must never drop an existing right: a retired
        # pen pal is not resurrected by premium alone, but a
        # default seat or an explicit ticket (points/referral
        # permanent, member/premium choice while subscribed)
        # earned before retirement stays open (review P1).
        # Default seat is not an earned right: retirement closes it
        # for everyone who has not communicated / holds no ticket
        # (new users must not auto-gain a retired pen pal).
        for r in rows:
            if r["character_id"] not in ids:
                ids.append(r["character_id"])
        for cid in communicated:
            if cid not in ids:
                ids.append(cid)
        return ids
    ids = [r["id"] for r in roster
           if r["unlocked_by_default"]
           and r["listing_status"] == "ready"]
    for r in rows:
        # Choice grants are subscription-scoped: after expiry they
        # re-lock unless actually written to (communicated arm
        # below re-adds those permanently). Points/referral grants
        # are earned and permanent.
        if (r["source"] in CHOICE_UNLOCK_SOURCES
                and plan not in ("member", "premium")
                and r["character_id"] not in communicated):
            continue
        if r["character_id"] not in ids:
            ids.append(r["character_id"])
    for cid in communicated:
        if cid not in ids:
            ids.append(cid)
    return ids


# ---- dashboard: AGGREGATES ONLY (privacy red line) ----

def _record_violation(conn, vtype: str, day: str | None = None) -> None:
    conn.execute(
        "INSERT INTO violation_stats (date, type, count) VALUES (?, ?, 1)"
        " ON CONFLICT(date, type) DO UPDATE SET count = count + 1",
        (day or _today(), vtype),
    )


def record_violation(vtype: str, day: str | None = None) -> None:
    with connect() as conn:
        _record_violation(conn, vtype, day)


# Semantic-review retry exhaustion: scheduler passes run every
# ~5 minutes, so 12 attempts ≈ 1 hour of classifier outage before
# the one-time aggregate alert. The letter keeps retrying after
# the alert (provider recovery self-heals); it is never sent
# unreviewed and never silently dropped.
REVIEW_MAX_ATTEMPTS = 12


# ReviewRejected backoff: a draft that still hits after revision
# would otherwise regenerate (2 generations + 2 reviews) every
# scheduler pass forever. Delay doubles from 5 minutes, capped at
# 6 hours; the letter is never dropped and never sent unreviewed.
REVIEW_REJECTED_BASE_MINUTES = 5
REVIEW_REJECTED_MAX_MINUTES = 360

# Generic LLMError backoff (prelaunch B): a provider failure /
# content-filter failure used to retry at full scheduler cadence
# forever with no next_retry_at and no alert — a down provider
# (or a letter that deterministically fails the filter) burned a
# generation call every pass indefinitely. Same shape as
# ReviewRejected: delay doubles from 5 minutes (one scheduler
# pass), capped at 6 hours, one-time aggregate alert at
# LLM_MAX_ATTEMPTS. The letter is never dropped; provider
# recovery self-heals after the backoff window. State shares the
# review_attempts row (one retry ledger per letter, one
# next_retry_at gate in replies.py); last_error_code tells the
# failure kinds apart, and the one-time alert is per letter
# across kinds — a letter already alerted for review exhaustion
# does not alert again for LLM exhaustion.
LLM_MAX_ATTEMPTS = 12
LLM_FAILURE_BASE_MINUTES = 5
LLM_FAILURE_MAX_MINUTES = 360
LLM_EXHAUSTED_ALERT = "回复生成重试耗尽告警"


def _record_review_failure(letter_id: int, error_code: str,
                           max_attempts: int,
                           backoff: bool,
                           base_minutes: int = REVIEW_REJECTED_BASE_MINUTES,
                           max_minutes: int = REVIEW_REJECTED_MAX_MINUTES,
                           alert_type: str = "语义审核重试耗尽告警") -> dict:
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    with connect() as conn:
        conn.execute(
            "INSERT INTO review_attempts"
            " (letter_id, attempts, alerted, last_error_code,"
            "  next_retry_at, updated_at)"
            " VALUES (?, 1, 0, ?, NULL, ?)"
            " ON CONFLICT(letter_id) DO UPDATE SET"
            " attempts = attempts + 1,"
            " last_error_code = excluded.last_error_code,"
            " updated_at = excluded.updated_at",
            (letter_id, error_code, now),
        )
        row = conn.execute(
            "SELECT attempts, alerted FROM review_attempts WHERE letter_id = ?",
            (letter_id,)).fetchone()
        attempts, alerted = int(row["attempts"]), int(row["alerted"])
        next_retry_at = None
        if backoff:
            delay = min(
                base_minutes * (2 ** (attempts - 1)),
                max_minutes)
            next_retry_at = (now_dt + timedelta(minutes=delay)).isoformat()
        conn.execute(
            "UPDATE review_attempts SET next_retry_at = ?"
            " WHERE letter_id = ?",
            (next_retry_at, letter_id))
        alerted_now = False
        if attempts >= max_attempts and not alerted:
            conn.execute(
                "UPDATE review_attempts SET alerted = 1 WHERE letter_id = ?",
                (letter_id,))
            _record_violation(conn, alert_type)
            alerted_now = True
    return {"attempts": attempts,
            "exhausted": attempts >= max_attempts,
            "alerted_now": alerted_now,
            "next_retry_at": next_retry_at}


def record_review_unavailable(letter_id: int,
                              error_code: str = "semantic_review_unavailable",
                              max_attempts: int = REVIEW_MAX_ATTEMPTS) -> dict:
    """One more unavailable semantic-review attempt for a queued
    letter. No backoff: provider recovery should self-heal on the
    next scheduler pass. Returns attempts/exhausted/alerted_now/
    next_retry_at (None)."""
    return _record_review_failure(letter_id, error_code, max_attempts,
                                  backoff=False)


def record_review_rejected(letter_id: int,
                           max_attempts: int = REVIEW_MAX_ATTEMPTS) -> dict:
    """One ReviewRejected (still hitting after revision): counts
    toward the same exhaustion alert and sets an exponential
    next_retry_at backoff so regeneration is not repeated every
    scheduler pass."""
    return _record_review_failure(
        letter_id, "semantic_review_rejected", max_attempts,
        backoff=True)


def record_llm_failure(letter_id: int,
                       error_code: str = "reply_generation_failed",
                       max_attempts: int = LLM_MAX_ATTEMPTS) -> dict:
    """One generic LLMError (provider failure / content-filter
    failure) for a queued letter: counts toward the exhaustion
    alert and sets an exponential next_retry_at backoff (5 min
    doubling, 6 h cap) so a down provider is not retried at full
    scheduler cadence forever. Returns attempts/exhausted/
    alerted_now/next_retry_at, same shape as the review paths."""
    return _record_review_failure(
        letter_id, error_code, max_attempts, backoff=True,
        base_minutes=LLM_FAILURE_BASE_MINUTES,
        max_minutes=LLM_FAILURE_MAX_MINUTES,
        alert_type=LLM_EXHAUSTED_ALERT)


def review_attempt_state(letter_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT letter_id, attempts, alerted, last_error_code,"
            " next_retry_at, updated_at"
            " FROM review_attempts WHERE letter_id = ?",
            (letter_id,)).fetchone()
    return dict(row) if row else None


def violation_summary(days: int = 30) -> list[dict]:
    since = (date.today() - timedelta(days=days - 1)).isoformat()
    with connect() as conn:
        rows = conn.execute(
            "SELECT type, SUM(count) AS count FROM violation_stats"
            " WHERE date >= ? GROUP BY type ORDER BY count DESC",
            (since,),
        ).fetchall()
    return [{"type": r["type"], "count": r["count"]} for r in rows]


def letters_by_character() -> list[dict]:
    """Letters per character (counts only — no text, no device)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT character_id, COUNT(*) AS letters,"
            " COUNT(DISTINCT device_id) AS devices FROM letters"
            " GROUP BY character_id ORDER BY letters DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def dashboard_stats() -> dict:
    today = _today()
    with connect() as conn:
        devices = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
        letters = conn.execute("SELECT COUNT(*) FROM letters").fetchone()[0]
        user_letters = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE direction = 'user'"
        ).fetchone()[0]
        replies = conn.execute(
            "SELECT COUNT(*) FROM letters WHERE direction = 'ai'"
        ).fetchone()[0]
        active_rels = conn.execute(
            "SELECT COUNT(*) FROM relationships WHERE status = 'active'"
        ).fetchone()[0]
        dau = conn.execute(
            "SELECT COUNT(DISTINCT device_id) FROM letters WHERE substr(created_at, 1, 10) = ?",
            (today,),
        ).fetchone()[0]
    return {
        "devices": devices,
        "letters": letters,
        "user_letters": user_letters,
        "replies": replies,
        "active_relationships": active_rels,
        "dau_today": dau,
        "characters": letters_by_character(),
        "violations": violation_summary(),
        "scheduler": scheduler_summary(),
    }

# ---- M1: email users / verification codes / captchas / rate limits ----

def create_user(email: str, password_hash: str, age: int | None, device_id: str,
                display_name: str | None = None,
                birth_date: str | None = None) -> dict:
    """Create an email account. `birth_date` (ISO YYYY-MM-DD, already
    validated by the caller) is encrypted at rest, like
    emergency_contact; legacy accounts pass None and keep NULL."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO users (email, password_hash, email_verified, verified_at,"
            " age, birth_date, device_id, display_name, created_at)"
            " VALUES (?, ?, 0, NULL, ?, ?, ?, ?, ?)",
            (email, password_hash, age,
             encrypt_text(birth_date) if birth_date else None,
             device_id, display_name, _now_iso()),
        )
    return get_user_by_email(email)


def get_user_by_email(email: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT email, password_hash, email_verified, verified_at, age,"
            " birth_date, device_id, display_name, region_country,"
            " region_state, created_at FROM users WHERE email = ?",
            (email,),
        ).fetchone()
    return _public_user(row)


def get_user_by_device(device_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT email, password_hash, email_verified, verified_at, age,"
            " birth_date, device_id, display_name, region_country,"
            " region_state, created_at FROM users WHERE device_id = ?",
            (device_id,),
        ).fetchone()
    return _public_user(row)


def _public_user(row: sqlite3.Row | None) -> dict | None:
    """User row with the birth date stripped: only `is_adult` /
    `has_birth_date` ever leave storage — the raw date is never
    returned to any caller."""
    if row is None:
        return None
    d = dict(row)
    raw_birth_date = d.pop("birth_date", None)
    d["has_birth_date"] = bool(raw_birth_date)
    d["is_adult"] = _is_adult(d.get("age"), raw_birth_date)
    return d


def update_user_display_name(email: str, display_name: str) -> dict | None:
    """Rename the user's virtual-world name. Takes effect immediately:
    the next reply generation reads it live from the users row."""
    with connect() as conn:
        conn.execute(
            "UPDATE users SET display_name = ? WHERE email = ?",
            (display_name, email),
        )
    return get_user_by_email(email)


def set_user_verified(email: str) -> dict | None:
    with connect() as conn:
        conn.execute(
            "UPDATE users SET email_verified = 1, verified_at = ? WHERE email = ?",
            (_now_iso(), email),
        )
    return get_user_by_email(email)


def update_user_password(email: str, password_hash: str) -> dict | None:
    with connect() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE email = ?",
            (password_hash, email),
        )
    return get_user_by_email(email)


ZERO_MERGE = {
    "merged": False,
    "letters_moved": 0,
    "points_moved": 0,
    "points_dropped_duplicate": 0,
    "relationships_moved": 0,
    "memories_moved": 0,
}


def merge_device_data(source_device_id: str, target_device_id: str,
                      retire_source: bool = False) -> dict:
    """Move ALL of one device's data under another device (anonymous ->
    email-account merge). Used when an email registration or login binds
    the currently-anonymous device: letters, point events, relationships,
    memories, persona, consolidation runs, unlocks and referrals all move
    to the target device.

    With retire_source=True (the registered-account flow) the source
    device row itself is deleted last, so its old anonymous token stops
    working (401 unknown_device) and the anonymous identity can no
    longer produce new data — the email account is the only identity
    from then on. A later anonymous re-auth under the same client id
    would create a fresh, empty device row; it never resurrects the
    moved data.

    No double-counting: a point event is dropped instead of moved when
    the target already has the same event — same (kind, ref_id) for
    write/read, same (kind, date) for login (the same dedupe rule
    award_point enforces). Idempotent: moved rows no longer live under
    the source, so a repeated merge moves nothing; every run is recorded
    in device_merges for audit. One transaction: all-or-nothing.
    """
    if not source_device_id or source_device_id == target_device_id:
        return dict(ZERO_MERGE)
    now = _now_iso()
    counts = dict(ZERO_MERGE)
    counts["merged"] = True
    with connect() as conn:
        # Batch 2 composite FKs key children by (id, device_id,
        # character_id): reassigning the tenant of letters/memories
        # and all child rows in one transaction needs FK checks
        # deferred to commit (PRAGMA defer_foreign_keys is
        # transaction-scoped and still checks everything at
        # COMMIT; the schema itself stays immediate-FK per 定稿).
        conn.execute("PRAGMA defer_foreign_keys=ON")
        # Letters: ids are globally unique, so a plain reassign is safe.
        cur = conn.execute(
            "UPDATE letters SET device_id = ? WHERE device_id = ?",
            (target_device_id, source_device_id),
        )
        counts["letters_moved"] = cur.rowcount

        # Point events: move, unless the target already has that event.
        src_points = conn.execute(
            "SELECT id, kind, ref_id, date FROM point_events WHERE device_id = ? ORDER BY id",
            (source_device_id,),
        ).fetchall()
        for p in src_points:
            if p["kind"] == "login":
                dup = conn.execute(
                    "SELECT 1 FROM point_events WHERE device_id = ? AND kind = 'login' AND date = ?",
                    (target_device_id, p["date"]),
                ).fetchone()
            elif p["ref_id"] is not None:
                dup = conn.execute(
                    "SELECT 1 FROM point_events WHERE device_id = ? AND kind = ? AND ref_id = ?",
                    (target_device_id, p["kind"], p["ref_id"]),
                ).fetchone()
            else:
                dup = conn.execute(
                    "SELECT 1 FROM point_events WHERE device_id = ? AND kind = ? AND date = ?",
                    (target_device_id, p["kind"], p["date"]),
                ).fetchone()
            if dup:
                conn.execute("DELETE FROM point_events WHERE id = ?", (p["id"],))
                counts["points_dropped_duplicate"] += 1
            else:
                conn.execute(
                    "UPDATE point_events SET device_id = ? WHERE id = ?",
                    (target_device_id, p["id"]),
                )
                counts["points_moved"] += 1

        # Relationships: one row per (device, character). No conflict ->
        # move. Conflict -> the target row wins, except a live source
        # relationship revives an ended target one.
        src_rels = conn.execute(
            "SELECT character_id, status FROM relationships WHERE device_id = ?",
            (source_device_id,),
        ).fetchall()
        for r in src_rels:
            tgt = conn.execute(
                "SELECT status FROM relationships WHERE device_id = ? AND character_id = ?",
                (target_device_id, r["character_id"]),
            ).fetchone()
            if tgt is None:
                conn.execute(
                    "UPDATE relationships SET device_id = ?"
                    " WHERE device_id = ? AND character_id = ?",
                    (target_device_id, source_device_id, r["character_id"]),
                )
                counts["relationships_moved"] += 1
            else:
                if r["status"] == "active" and tgt["status"] == "ended":
                    conn.execute(
                        "UPDATE relationships SET status = 'active', ended_at = NULL,"
                        " reconnect_until = NULL, updated_at = ?"
                        " WHERE device_id = ? AND character_id = ?",
                        (now, target_device_id, r["character_id"]),
                    )
                    counts["relationships_moved"] += 1
                conn.execute(
                    "DELETE FROM relationships WHERE device_id = ? AND character_id = ?",
                    (source_device_id, r["character_id"]),
                )

        # Memories + Batch 2 child rows: plain tenant reassign
        # under deferred FK checks (above). Subject label hashes
        # are keyed by device, so recompute them for the target.
        cur = conn.execute(
            "UPDATE memories SET device_id = ? WHERE device_id = ?",
            (target_device_id, source_device_id),
        )
        counts["memories_moved"] = cur.rowcount
        for table in ("memory_revisions", "memory_sources",
                      "memory_control_events", "memory_anchor",
                      "memory_usage", "correction_log",
                      "memory_embeddings", "memory_anchor_events"):
            if not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                    " AND name = ?", (table,)).fetchone():
                continue
            conn.execute(
                f"UPDATE {table} SET device_id = ? WHERE device_id = ?",
                (target_device_id, source_device_id))
        for subject in conn.execute(
                "SELECT subject_id, character_id, subject_label"
                " FROM memory_subjects WHERE device_id = ?",
                (source_device_id,)).fetchall():
            label = decrypt_or_keep(subject["subject_label"])
            new_hash = hmac_digest(
                f"{target_device_id}\x00"
                f"{subject['character_id']}\x00{label}")
            clash = conn.execute(
                "SELECT subject_id FROM memory_subjects"
                " WHERE device_id = ? AND character_id = ?"
                " AND subject_label_hash = ? AND deleted_at IS NULL",
                (target_device_id, subject["character_id"],
                 new_hash)).fetchone()
            if clash:
                # Same label already registered under the target.
                # Committed revisions are NEVER updated, so the
                # merged subject registry row is kept as a second
                # subject_id for the same label (hash salted with
                # its own id to satisfy the unique index); future
                # label lookups find the target's original subject.
                conn.execute(
                    "UPDATE memory_subjects SET device_id = ?,"
                    " subject_label_hash = ? WHERE subject_id = ?",
                    (target_device_id,
                     hmac_digest(f"{target_device_id}\x00"
                                 f"{subject['character_id']}\x00"
                                 f"{label}\x00merged:"
                                 f"{subject['subject_id']}"),
                     subject["subject_id"]))
            else:
                conn.execute(
                    "UPDATE memory_subjects SET device_id = ?,"
                    " subject_label_hash = ? WHERE subject_id = ?",
                    (target_device_id, new_hash,
                     subject["subject_id"]))
        # Memory stop-all switch + consolidation queue/ledger
        # follow the account too.
        # Fail-closed merge: if either identity stopped memory
        # for a character, the merged account stays stopped
        # (MAX(disabled_all)), never silently re-enabled.
        conn.execute(
            "INSERT INTO memory_settings"
            " (device_id, character_id, disabled_all,"
            "  embedding_enabled, updated_at)"
            " SELECT ?, character_id, disabled_all,"
            "  embedding_enabled, ?"
            " FROM memory_settings WHERE device_id = ?"
            " ON CONFLICT(device_id, character_id) DO UPDATE SET"
            " disabled_all = MAX(memory_settings.disabled_all,"
            " excluded.disabled_all),"
            # Either identity opted out of cloud embedding -> the
            # merged account stays opted out (MIN, fail-closed).
            " embedding_enabled = MIN("
            "  memory_settings.embedding_enabled,"
            "  excluded.embedding_enabled),"
            " updated_at = excluded.updated_at",
            (target_device_id, now, source_device_id))
        conn.execute(
            "DELETE FROM memory_settings WHERE device_id = ?",
            (source_device_id,))
        # Batch 4 dual-review P1 (Gemini): if the merged switch
        # landed at embedding_enabled=0 for a character (either
        # identity had opted out), that character's migrated /
        # pre-existing vectors are deleted in this transaction —
        # opt-out must not leave stored vectors behind. (There is
        # no keep_existing choice in a merge; fail-closed.)
        if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'memory_embeddings'").fetchone():
            conn.execute(
                "DELETE FROM memory_embeddings"
                " WHERE device_id = ? AND character_id IN"
                "  (SELECT character_id FROM memory_settings"
                "   WHERE device_id = ?"
                "   AND embedding_enabled = 0)",
                (target_device_id, target_device_id))
        for table in ("consolidation_pending", "consolidation_applied"):
            conn.execute(
                f"UPDATE {table} SET device_id = ? WHERE device_id = ?",
                (target_device_id, source_device_id))

        # Persona: one row per (device, character). A target row that is
        # still a never-touched default (0 interactions, empty summary)
        # is replaced by the source's lived-in row; otherwise the target
        # row wins and the source row is dropped.
        src_personas = conn.execute(
            "SELECT character_id, relationship_stage, summary, traits,"
            " interaction_count FROM persona WHERE device_id = ?",
            (source_device_id,),
        ).fetchall()
        for p in src_personas:
            tgt = conn.execute(
                "SELECT interaction_count, summary FROM persona"
                " WHERE device_id = ? AND character_id = ?",
                (target_device_id, p["character_id"]),
            ).fetchone()
            if tgt is None:
                conn.execute(
                    "UPDATE persona SET device_id = ? WHERE device_id = ? AND character_id = ?",
                    (target_device_id, source_device_id, p["character_id"]),
                )
                conn.execute(
                    "UPDATE persona_summary_versions SET device_id = ?"
                    " WHERE device_id = ? AND character_id = ?",
                    (target_device_id, source_device_id, p["character_id"]),
                )
            elif (
                tgt["interaction_count"] == 0
                and decrypt_or_keep(tgt["summary"] or "") == ""
            ):
                conn.execute(
                    "DELETE FROM persona_summary_versions"
                    " WHERE device_id = ? AND character_id = ?",
                    (target_device_id, p["character_id"]),
                )
                conn.execute(
                    "DELETE FROM persona WHERE device_id = ? AND character_id = ?",
                    (target_device_id, p["character_id"]),
                )
                conn.execute(
                    "UPDATE persona SET device_id = ? WHERE device_id = ? AND character_id = ?",
                    (target_device_id, source_device_id, p["character_id"]),
                )
                conn.execute(
                    "UPDATE persona_summary_versions SET device_id = ?"
                    " WHERE device_id = ? AND character_id = ?",
                    (target_device_id, source_device_id, p["character_id"]),
                )
            else:
                conn.execute(
                    "DELETE FROM persona_summary_versions"
                    " WHERE device_id = ? AND character_id = ?",
                    (source_device_id, p["character_id"]),
                )
                conn.execute(
                    "DELETE FROM persona WHERE device_id = ? AND character_id = ?",
                    (source_device_id, p["character_id"]),
                )

        # Consolidation runs: one row per (device, character); keep the
        # target's when both exist (the later run is the fresher one).
        src_runs = conn.execute(
            "SELECT character_id FROM consolidation_runs WHERE device_id = ?",
            (source_device_id,),
        ).fetchall()
        for r in src_runs:
            tgt = conn.execute(
                "SELECT 1 FROM consolidation_runs WHERE device_id = ? AND character_id = ?",
                (target_device_id, r["character_id"]),
            ).fetchone()
            if tgt is None:
                conn.execute(
                    "UPDATE consolidation_runs SET device_id = ?"
                    " WHERE device_id = ? AND character_id = ?",
                    (target_device_id, source_device_id, r["character_id"]),
                )
            else:
                conn.execute(
                    "DELETE FROM consolidation_runs WHERE device_id = ? AND character_id = ?",
                    (source_device_id, r["character_id"]),
                )

        # Unlocks: INSERT OR IGNORE moves each grant once.
        cur = conn.execute(
            "INSERT OR IGNORE INTO unlocks (device_id, character_id, source, created_at)"
            " SELECT ?, character_id, source, created_at FROM unlocks WHERE device_id = ?",
            (target_device_id, source_device_id),
        )
        conn.execute("DELETE FROM unlocks WHERE device_id = ?", (source_device_id,))

        # Enclosed photos: the no-repeat record follows the letters.
        conn.execute(
            "INSERT OR IGNORE INTO enclosed_photos"
            " (device_id, character_id, photo_id, letter_id, created_at)"
            " SELECT ?, character_id, photo_id, letter_id, created_at"
            " FROM enclosed_photos WHERE device_id = ?",
            (target_device_id, source_device_id),
        )
        conn.execute(
            "DELETE FROM enclosed_photos WHERE device_id = ?",
            (source_device_id,),
        )

        # Postmark region: a region set during anonymous browsing
        # fills the account device only while it is still unset.
        src_region = conn.execute(
            "SELECT region_country, region_state, region_source FROM devices"
            " WHERE device_id = ?", (source_device_id,),
        ).fetchone()
        tgt_region = conn.execute(
            "SELECT region_country, region_state FROM devices"
            " WHERE device_id = ?", (target_device_id,),
        ).fetchone()
        if src_region and tgt_region and not (
                tgt_region["region_country"] or tgt_region["region_state"]):
            conn.execute(
                "UPDATE devices SET region_country = ?, region_state = ?,"
                " region_source = ? WHERE device_id = ?",
                (src_region["region_country"], src_region["region_state"],
                 src_region["region_source"], target_device_id),
            )
            conn.execute(
                "UPDATE users SET region_country = ?, region_state = ?"
                " WHERE device_id = ?",
                (src_region["region_country"], src_region["region_state"],
                 target_device_id),
            )

        # Subscriptions: a purchase verified while anonymous follows
        # the account. Identity columns are globally unique, so a
        # plain reassign cannot collide.
        conn.execute(
            "UPDATE subscriptions SET device_id = ?, updated_at = ?"
            " WHERE device_id = ?",
            (target_device_id, now, source_device_id),
        )

        # Referrals: the source's invites now come from the target; a
        # referred device already recorded under the target keeps its row.
        conn.execute(
            "UPDATE referrals SET inviter_device_id = ? WHERE inviter_device_id = ?",
            (target_device_id, source_device_id),
        )
        src_refd = conn.execute(
            "SELECT id, inviter_device_id FROM referrals"
            " WHERE referred_device_id = ?",
            (source_device_id,),
        ).fetchall()
        for r in src_refd:
            tgt = conn.execute(
                "SELECT 1 FROM referrals WHERE referred_device_id = ?",
                (target_device_id,),
            ).fetchone()
            # Prelaunch A2: a merge must not launder eligibility.
            # Moving the row onto the target is refused (row dropped)
            # when it would become a self-referral (inviter merging
            # their own referred anonymous device into themselves) or
            # when the target has already written a letter (an
            # established writer cannot be claimed retroactively —
            # the same rule record_referral enforces; letters were
            # moved above, so this also covers source letters).
            target_wrote = conn.execute(
                "SELECT 1 FROM letters WHERE device_id = ?"
                " AND direction = 'user' LIMIT 1",
                (target_device_id,)).fetchone()
            if (tgt is None and not target_wrote
                    and r["inviter_device_id"] != target_device_id):
                conn.execute(
                    "UPDATE referrals SET referred_device_id = ? WHERE id = ?",
                    (target_device_id, r["id"]),
                )
            else:
                conn.execute("DELETE FROM referrals WHERE id = ?", (r["id"],))
        # The inviter-side move above can likewise create a
        # self-referral (source had invited the target); never keep one.
        conn.execute(
            "DELETE FROM referrals WHERE inviter_device_id = ?"
            " AND referred_device_id = ?",
            (target_device_id, target_device_id))

        # Batch 6: journal disclosure/usage + private-guard
        # ownership follow the merged account (conflicts keep the
        # target row so nothing already told gets repeated).
        from . import journal as _journal
        counts.update(_journal.merge_device_journal_data(
            conn, source_device_id, target_device_id))

        # Wallet 1B: settled aggregates + unsettled reservations
        # follow the account in this same transaction.
        from . import usage_ledger as _usage_ledger
        _usage_ledger.merge_principal_in_txn(
            conn, source_device_id, target_device_id)

        conn.execute(
            "INSERT INTO device_merges (source_device_id, target_device_id,"
            " letters_moved, points_moved, points_dropped_duplicate,"
            " relationships_moved, memories_moved, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source_device_id, target_device_id,
                counts["letters_moved"], counts["points_moved"],
                counts["points_dropped_duplicate"],
                counts["relationships_moved"], counts["memories_moved"], now,
            ),
        )
        if retire_source:
            # Retire the anonymous identity: its token stops working and
            # it can no longer produce new data. All of its data already
            # lives under the target device (see above).
            conn.execute(
                "DELETE FROM devices WHERE device_id = ?", (source_device_id,)
            )
    return counts


def create_verification_code(email: str, purpose: str, code_hash: str, expires_at: str) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO verification_codes (email, purpose, code_hash, expires_at,"
            " attempts, used, created_at) VALUES (?, ?, ?, ?, 0, 0, ?)",
            (email, purpose, code_hash, expires_at, _now_iso()),
        )
        return cur.lastrowid


def get_latest_unused_code(email: str, purpose: str | None = None) -> dict | None:
    """Latest unused code for this email. Without `purpose`, any
    purpose (verify/reset share the same 6-digit code channel, as
    before). With `purpose`, only that purpose — account deletion
    passes purpose="delete" so a verify/reset code can never be
    replayed to delete the account."""
    sql = (
        "SELECT id, email, purpose, code_hash, expires_at, attempts, used, created_at"
        " FROM verification_codes WHERE email = ? AND used = 0"
    )
    params: tuple = (email,)
    if purpose is not None:
        sql += " AND purpose = ?"
        params = (email, purpose)
    sql += " ORDER BY id DESC LIMIT 1"
    with connect() as conn:
        row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def increment_code_attempts(code_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE verification_codes SET attempts = attempts + 1 WHERE id = ?",
            (code_id,),
        )


def mark_code_used(code_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE verification_codes SET used = 1 WHERE id = ?", (code_id,)
        )


def invalidate_codes_for_email(email: str) -> None:
    """Mark every code for this email used (e.g. after a password reset)."""
    with connect() as conn:
        conn.execute(
            "UPDATE verification_codes SET used = 1 WHERE email = ?", (email,)
        )


def store_captcha(token: str, code_hash: str, expires_at: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO captchas (token, code_hash, expires_at, created_at)"
            " VALUES (?, ?, ?, ?)",
            (token, code_hash, expires_at, _now_iso()),
        )


def consume_captcha(token: str) -> dict | None:
    """Fetch + delete a captcha in one step: single use, success or fail."""
    with connect() as conn:
        row = conn.execute(
            "SELECT token, code_hash, expires_at, created_at FROM captchas WHERE token = ?",
            (token,),
        ).fetchone()
        if row:
            conn.execute("DELETE FROM captchas WHERE token = ?", (token,))
    return dict(row) if row else None


def record_send_event(email: str, ip: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO email_send_events (email, ip, created_at) VALUES (?, ?, ?)",
            (email, ip, _now_iso()),
        )


def count_send_events(email: str | None = None, ip: str | None = None, since: str = "") -> int:
    q = "SELECT COUNT(*) FROM email_send_events WHERE created_at >= ?"
    params: list = [since]
    if email is not None:
        q += " AND email = ?"
        params.append(email)
    if ip is not None:
        q += " AND ip = ?"
        params.append(ip)
    with connect() as conn:
        row = conn.execute(q, params).fetchone()
    return row[0]


def latest_send_event_at(email: str, since: str = "") -> str | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT created_at FROM email_send_events WHERE email = ? AND created_at >= ?"
            " ORDER BY id DESC LIMIT 1",
            (email, since),
        ).fetchone()
    return row["created_at"] if row else None


def record_send_failure(email: str, ip: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO email_send_failures (email, ip, created_at) VALUES (?, ?, ?)",
            (email, ip, _now_iso()),
        )


def count_send_failures(email: str | None = None, ip: str | None = None, since: str = "") -> int:
    q = "SELECT COUNT(*) FROM email_send_failures WHERE created_at >= ?"
    params: list = [since]
    if email is not None:
        q += " AND email = ?"
        params.append(email)
    if ip is not None:
        q += " AND ip = ?"
        params.append(ip)
    with connect() as conn:
        row = conn.execute(q, params).fetchone()
    return row[0]


# ---- H2: login brute-force protection ----

def record_login_failure(kind: str, ip: str, account: str = "") -> None:
    """Log one failed login. Only kind / IP / account / time are
    stored — never a password or password hash."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO login_attempts (kind, ip, account, created_at)"
            " VALUES (?, ?, ?, ?)",
            (kind, ip, account, _now_iso()),
        )


def count_login_failures(kind: str, ip: str, account: str = "",
                         since: str = "") -> int:
    q = "SELECT COUNT(*) FROM login_attempts WHERE kind = ? AND ip = ? AND created_at >= ?"
    params: list = [kind, ip, since]
    if account:
        q += " AND account = ?"
        params.append(account)
    with connect() as conn:
        row = conn.execute(q, params).fetchone()
    return row[0]


def latest_login_failure_at(kind: str, ip: str, account: str = "",
                            since: str = "") -> str | None:
    q = ("SELECT MAX(created_at) FROM login_attempts"
         " WHERE kind = ? AND ip = ? AND created_at >= ?")
    params: list = [kind, ip, since]
    if account:
        q += " AND account = ?"
        params.append(account)
    with connect() as conn:
        row = conn.execute(q, params).fetchone()
    return row[0] if row else None


def clear_login_failures(kind: str, ip: str, account: str = "") -> None:
    """Clear the failure log after a successful login (or an admin
    unlock). With no account given, clears that kind+IP entirely."""
    q = "DELETE FROM login_attempts WHERE kind = ? AND ip = ?"
    params: list = [kind, ip]
    if account:
        q += " AND account = ?"
        params.append(account)
    with connect() as conn:
        conn.execute(q, params)


def login_lock_retry_after(kind: str, ip: str, account: str,
                           max_failures: int, lock_seconds: int) -> int:
    """Seconds until the current login lockout lifts, or 0 when not
    locked. A lock starts once `max_failures` failures happened inside
    the last `lock_seconds` and lasts `lock_seconds` after the latest
    failure — so each further failed attempt extends the lock."""
    since = (datetime.now(timezone.utc) - timedelta(seconds=lock_seconds)).isoformat()
    if count_login_failures(kind, ip, account, since) < max_failures:
        return 0
    latest = latest_login_failure_at(kind, ip, account, since)
    if not latest:
        return 0
    try:
        locked_until = datetime.fromisoformat(latest) + timedelta(seconds=lock_seconds)
    except ValueError:
        return lock_seconds
    return max(1, int((locked_until - datetime.now(timezone.utc)).total_seconds()))
