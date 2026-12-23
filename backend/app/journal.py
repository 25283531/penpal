"""Character journal, public side (Batch 6, 定稿 §8).

Four-object model, physically split by module:

- This module owns the PUBLIC objects only: character_base_state,
  character_public_journal, character_behavior_state,
  journal_disclosure and journal_usage. Reply-context assembly
  (app/context.py) may import this module and nothing more.
- The private object lives in app/journal_vault.py behind its own
  DAO and its own derived encryption key. This module never reads
  it, never joins it, and exposes no interface to it — the reply
  prompt assembly path therefore cannot splice private material
  into a prompt even by accident (定稿 §8.2/§8.3, PRIV-05).
- app/journal_guard.py is the only post-generation checker allowed
  to read the private side, and it is separate from assembly.

Journal content is character-global official "current life" state,
pre-produced and human-reviewed through the admin console. It must
never absorb user private memory: the creation APIs below accept
no user-memory input (forbidden keys are rejected) and this module
never queries the user-memory tables (定稿 §8.6).

Ari (AI01) has no human journal: creating any journal event or
behavior state for an AI persona is refused here, and context
selection returns nothing for it — its base state is a system
state only (定稿 §8.4.6).
"""
import json
import re
import secrets
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .characters import BY_ID, CHARACTERS

# Mirrors evolution.STAGE_ORDER (kept local to avoid an import cycle
# through context -> journal -> evolution -> database).
STAGE_ORDER = {"初识": 0, "熟悉": 1, "默契": 2, "知己": 3}
EVENT_TYPES = {"transition", "activity", "milestone",
               "ongoing_state", "resolution"}
EVENT_LEVELS = {"L1", "L2"}  # L3 core identity never goes via journal
EVENT_STATUSES = {"draft", "approved", "rejected", "revoked"}
BEHAVIOR_SCOPES = {"global", "private_guard"}
# Disclosure levels: "public" records a public-text mention only
# and grants NOTHING; only a "disclosed" row grants disclosed_text
# to that device (review P1-2). Assembly checks the level, never
# mere row existence.
DISCLOSURE_LEVELS = {"public", "disclosed"}

# De-themed behavior labels ONLY (定稿 §8.2): generic tone labels
# that reveal no topic, person, place or cause. Anything outside
# this whitelist — e.g. a family_topic_sensitive style label that
# leaks the secret's theme — is rejected at write time and ignored
# at read time (defense in depth against hand-edited rows).
BEHAVIOR_LABELS = {
    "reserved": ("比平时更克制、话少一些", "more reserved and brief than usual"),
    "low_energy": ("精力偏低，语气放缓", "lower energy, a slower tone"),
    "quieter_than_usual": ("比平时安静", "quieter than usual"),
    "slower_to_reply": ("回复节奏放慢", "a slower reply rhythm"),
    "brief_replies": ("回信更简短", "shorter replies"),
    "warm_but_private": ("依然温暖，但对自己的事少谈",
                         "still warm, but talks less about their own affairs"),
    "needs_space": ("需要一点独处空间的口吻",
                    "a tone that asks for a little space"),
    "cheerful": ("心情明快", "a brighter mood"),
    "busy_period": ("这段时间比较忙的口吻", "the tone of a busy stretch"),
    "reflective": ("偏沉思、回望的口吻", "a reflective tone"),
}

# Global behavior state source whitelist (定稿 §8.2/§8.6): public
# profile, public journal, approved public state. The private side
# is deliberately absent — it can never auto-derive global behavior.
GLOBAL_BEHAVIOR_SOURCES = {"public_profile", "public_journal",
                           "approved_public_state"}
PRIVATE_GUARD_SOURCES = {"vault_review", "admin_review"}
EVENT_SOURCES = {"admin", "public_profile", "public_journal",
                 "approved_public_state"}

# Keys that would smuggle user private memory into the journal.
FORBIDDEN_INPUT_KEYS = {
    "user_memory", "user_memories", "memory_text", "memory_id",
    "letter_text", "letter_id", "user_letter", "device_memory",
    "persona_summary", "summary",
    # The public DAO must never receive private material or a
    # nested behavior payload; journal_admin strips both before
    # calling it and routes them to their own objects.
    "private_truth", "behavior",
}

DDL = """
CREATE TABLE IF NOT EXISTS character_base_state (
    character_id TEXT PRIMARY KEY,
    home_city_zh TEXT NOT NULL DEFAULT '',
    home_city_en TEXT NOT NULL DEFAULT '',
    occupation_zh TEXT NOT NULL DEFAULT '',
    occupation_en TEXT NOT NULL DEFAULT '',
    routine_zh TEXT NOT NULL DEFAULT '',
    routine_en TEXT NOT NULL DEFAULT '',
    state_json TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'seed_profile',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS character_public_journal (
    event_id TEXT PRIMARY KEY,
    character_id TEXT NOT NULL,
    public_text_zh TEXT NOT NULL DEFAULT '',
    public_text_en TEXT NOT NULL DEFAULT '',
    disclosed_text_zh TEXT NOT NULL DEFAULT '',
    disclosed_text_en TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL DEFAULT 'activity'
        CHECK (event_type IN ('transition','activity','milestone',
                              'ongoing_state','resolution')),
    starts_at TEXT NOT NULL,
    ends_at TEXT,
    timezone TEXT NOT NULL DEFAULT 'UTC',
    location_zh TEXT NOT NULL DEFAULT '',
    location_en TEXT NOT NULL DEFAULT '',
    state_after_event_json TEXT NOT NULL DEFAULT '{}',
    disclose_stage TEXT NOT NULL DEFAULT '初识',
    event_level TEXT NOT NULL DEFAULT 'L1'
        CHECK (event_level IN ('L1','L2')),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft','approved','rejected','revoked')),
    version INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'admin',
    supersedes_event_id TEXT,
    related_event_id TEXT,
    consistency_group TEXT,
    approved_by TEXT,
    approved_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_public_journal_char
    ON character_public_journal (character_id, status, starts_at);
CREATE TABLE IF NOT EXISTS character_behavior_state (
    behavior_id TEXT PRIMARY KEY,
    event_id TEXT,
    character_id TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('global','private_guard')),
    scope_owner_id TEXT,
    label TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft','approved','rejected','revoked')),
    authorized INTEGER NOT NULL DEFAULT 0,
    starts_at TEXT,
    ends_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    approved_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((scope = 'global' AND scope_owner_id IS NULL)
        OR (scope = 'private_guard' AND scope_owner_id IS NOT NULL
            AND scope_owner_id <> ''))
);
CREATE INDEX IF NOT EXISTS idx_behavior_char
    ON character_behavior_state (character_id, scope, status);
CREATE TABLE IF NOT EXISTS journal_disclosure (
    disclosure_id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    disclosed_at TEXT NOT NULL,
    disclosure_level TEXT NOT NULL DEFAULT 'public',
    disclosed_version INTEGER NOT NULL DEFAULT 1,
    disclosure_source TEXT NOT NULL DEFAULT 'admin',
    UNIQUE (device_id, character_id, event_id, disclosed_version)
);
CREATE TABLE IF NOT EXISTS journal_usage (
    usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    mentioned_at TEXT NOT NULL,
    letter_id INTEGER,
    text_kind TEXT NOT NULL DEFAULT 'public',
    UNIQUE (device_id, character_id, event_id, text_kind)
);
"""


class JournalError(ValueError):
    """Validation / consistency refusal. Message is operator-safe:
    it never carries private material (this module has none)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _connect():
    from . import database
    return database.connect()


def parse_time(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            raise JournalError(f"invalid timestamp: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_ai_persona(character_id: str) -> bool:
    char = BY_ID.get(character_id) or {}
    return bool(char.get("is_ai_persona"))


def _require_character(character_id: str) -> dict:
    char = BY_ID.get(character_id)
    if char is None:
        raise JournalError(f"unknown character: {character_id}")
    return char


def _require_human(character_id: str) -> dict:
    char = _require_character(character_id)
    if char.get("is_ai_persona"):
        raise JournalError(
            "AI persona (Ari) has no human journal / private layer; "
            "its journal is system state only")
    return char


def reject_forbidden_inputs(payload: dict,
                            allow: frozenset = frozenset()) -> None:
    """Journal creation must not accept user-memory input (§8.6).
    The bundle service may allow its own routed keys
    (private_truth / behavior); the public DAO never does."""
    bad = (FORBIDDEN_INPUT_KEYS - set(allow)) & set(payload or {})
    if bad:
        raise JournalError(
            "journal input must not carry user memory fields: "
            + ", ".join(sorted(bad)))


# ------------------------------------------------------------------
# Schema + base-state seed
# ------------------------------------------------------------------

def _migrate_usage_text_kind(conn: sqlite3.Connection) -> None:
    """journal_usage gained text_kind (Gemini review P1-1): public
    and disclosed mentions dedupe separately, so mentioning the
    public text never blocks a later disclosed grant. Pre-existing
    rows were all recorded without a kind; they are public
    mentions (a disclosed mention also wrote a disclosed-level
    disclosure row, and assembly re-checks that grant), so they
    migrate as 'public'. Rebuilds the table when the column is
    missing (the UNIQUE constraint changes with it). Idempotent."""
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(journal_usage)").fetchall()}
    if not cols or "text_kind" in cols:
        return
    conn.executescript("""
        CREATE TABLE journal_usage_new (
            usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            character_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            mentioned_at TEXT NOT NULL,
            letter_id INTEGER,
            text_kind TEXT NOT NULL DEFAULT 'public',
            UNIQUE (device_id, character_id, event_id, text_kind)
        );
        INSERT OR IGNORE INTO journal_usage_new
            (usage_id, device_id, character_id, event_id,
             mentioned_at, letter_id, text_kind)
            SELECT usage_id, device_id, character_id, event_id,
                   mentioned_at, letter_id, 'public'
            FROM journal_usage;
        INSERT OR IGNORE INTO journal_usage_new
            (device_id, character_id, event_id, mentioned_at,
             letter_id, text_kind)
            SELECT u.device_id, u.character_id, u.event_id,
                   u.mentioned_at, u.letter_id, 'disclosed'
            FROM journal_usage u
            JOIN journal_disclosure d
              ON d.device_id = u.device_id
             AND d.character_id = u.character_id
             AND d.event_id = u.event_id
             AND d.disclosure_level = 'disclosed'
             AND d.disclosure_source = 'reply_mention';
        DROP TABLE journal_usage;
        ALTER TABLE journal_usage_new RENAME TO journal_usage;
    """)


def ensure_tables(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or _connect()
    try:
        conn.executescript(DDL)
        _migrate_usage_text_kind(conn)
        seed_base_states(conn)
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def _base_state_seed(char: dict) -> dict:
    city_zh = char.get("city") or ""
    city_en = char.get("city_en") or city_zh
    occ_zh = char.get("occupation") or ""
    occ_en = char.get("occupation_en") or occ_zh
    if char.get("is_ai_persona"):
        routine_zh = "系统状态：AI 数字知己，无真人日常行程。"
        routine_en = ("System state: an AI digital confidant with no "
                      "human daily routine.")
    else:
        # Deterministic derivation from the fixed profile only —
        # no invented current-life specifics (Batch 6 seed rule).
        routine_zh = f"日常在{city_zh}生活，工作是{occ_zh}。"
        routine_en = f"Daily life in {city_en}, working as {occ_en}."
    return {
        "character_id": char["id"],
        "home_city_zh": city_zh, "home_city_en": city_en,
        "occupation_zh": occ_zh, "occupation_en": occ_en,
        "routine_zh": routine_zh, "routine_en": routine_en,
        "state_json": json.dumps(
            {"location_zh": city_zh, "location_en": city_en,
             "activity_zh": routine_zh, "activity_en": routine_en,
             "is_ai_persona": bool(char.get("is_ai_persona"))},
            ensure_ascii=False),
    }


def seed_base_states(conn: sqlite3.Connection) -> int:
    """Insert one structured base state per character (21), derived
    deterministically from the fixed profile city/occupation.
    Existing rows are left untouched (operator edits win)."""
    now = _now_iso()
    inserted = 0
    for char in CHARACTERS:
        seed = _base_state_seed(char)
        cur = conn.execute(
            "INSERT OR IGNORE INTO character_base_state"
            " (character_id, home_city_zh, home_city_en,"
            "  occupation_zh, occupation_en, routine_zh, routine_en,"
            "  state_json, version, source, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'seed_profile', ?)",
            (seed["character_id"], seed["home_city_zh"],
             seed["home_city_en"], seed["occupation_zh"],
             seed["occupation_en"], seed["routine_zh"],
             seed["routine_en"], seed["state_json"], now))
        inserted += cur.rowcount
    return inserted


def get_base_state(character_id: str,
                   conn: sqlite3.Connection | None = None) -> dict | None:
    own = conn is None
    conn = conn or _connect()
    try:
        row = conn.execute(
            "SELECT * FROM character_base_state WHERE character_id = ?",
            (character_id,)).fetchone()
        if row is None:
            char = BY_ID.get(character_id)
            if char is None:
                return None
            seed = _base_state_seed(char)
            seed.update({"version": 1, "source": "seed_profile",
                         "updated_at": None})
            return seed
        return dict(row)
    finally:
        if own:
            conn.close()


def list_base_states() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM character_base_state ORDER BY character_id"
        ).fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------
# Public journal + behavior state writes (admin / review flow)
# ------------------------------------------------------------------

_STATE_AFTER_KEYS = {"location_zh", "location_en",
                     "activity_zh", "activity_en"}


def _validate_state_after(raw) -> str:
    if raw is None or raw == "":
        return "{}"
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise JournalError("state_after_event must be a JSON object")
    if not isinstance(raw, dict):
        raise JournalError("state_after_event must be an object")
    bad = set(raw) - _STATE_AFTER_KEYS
    if bad:
        raise JournalError(
            "state_after_event keys not allowed: " + ", ".join(sorted(bad)))
    cleaned = {k: str(v)[:300] for k, v in raw.items() if str(v).strip()}
    return json.dumps(cleaned, ensure_ascii=False)


def create_public_event(payload: dict,
                        conn: sqlite3.Connection | None = None) -> dict:
    """Create one draft public-journal event. Public/disclosed text
    may both be empty (a private-only event registry row); such a
    row is never injected. No user-memory input is accepted."""
    reject_forbidden_inputs(payload)
    character_id = str(payload.get("character_id") or "")
    _require_human(character_id)
    event_type = payload.get("event_type") or "activity"
    if event_type not in EVENT_TYPES:
        raise JournalError(f"bad event_type: {event_type}")
    level = payload.get("event_level") or "L1"
    if level not in EVENT_LEVELS:
        raise JournalError(
            "event_level L3 (core identity) never goes via journal")
    disclose_stage = payload.get("disclose_stage") or "初识"
    if disclose_stage not in STAGE_ORDER:
        raise JournalError(f"bad disclose_stage: {disclose_stage}")
    source = payload.get("source") or "admin"
    if source not in EVENT_SOURCES:
        raise JournalError(f"bad journal source: {source}")
    starts = parse_time(payload.get("starts_at"))
    if starts is None:
        raise JournalError("starts_at is required")
    ends = parse_time(payload.get("ends_at"))
    if ends is not None and ends <= starts:
        raise JournalError("ends_at must be after starts_at")
    tz_name = str(payload.get("timezone") or "UTC")
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise JournalError(f"unknown timezone: {tz_name}")
    event_id = str(payload.get("event_id") or
                   f"je-{secrets.token_hex(8)}")
    now = _now_iso()
    own = conn is None
    conn = conn or _connect()
    try:
        conn.execute(
            "INSERT INTO character_public_journal"
            " (event_id, character_id, public_text_zh, public_text_en,"
            "  disclosed_text_zh, disclosed_text_en, event_type,"
            "  starts_at, ends_at, timezone, location_zh, location_en,"
            "  state_after_event_json, disclose_stage, event_level,"
            "  status, version, source, supersedes_event_id,"
            "  related_event_id, consistency_group, created_at,"
            "  updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            "         'draft', 1, ?, ?, ?, ?, ?, ?)",
            (event_id, character_id,
             str(payload.get("public_text_zh") or "")[:2000],
             str(payload.get("public_text_en") or "")[:4000],
             str(payload.get("disclosed_text_zh") or "")[:2000],
             str(payload.get("disclosed_text_en") or "")[:4000],
             event_type, starts.isoformat(),
             ends.isoformat() if ends else None, tz_name,
             str(payload.get("location_zh") or "")[:200],
             str(payload.get("location_en") or "")[:200],
             _validate_state_after(payload.get("state_after_event")),
             disclose_stage, level, source,
             payload.get("supersedes_event_id") or None,
             payload.get("related_event_id") or None,
             payload.get("consistency_group") or None,
             now, now))
        row = conn.execute(
            "SELECT * FROM character_public_journal WHERE event_id = ?",
            (event_id,)).fetchone()
        result = dict(row) if row else None
        if own:
            conn.commit()
    except sqlite3.IntegrityError as e:
        raise JournalError(f"journal event rejected: {e}") from e
    finally:
        if own:
            conn.close()
    return result


def get_public_event(event_id: str,
                     conn: sqlite3.Connection | None = None) -> dict | None:
    own = conn is None
    conn = conn or _connect()
    try:
        row = conn.execute(
            "SELECT * FROM character_public_journal WHERE event_id = ?",
            (event_id,)).fetchone()
        return dict(row) if row else None
    finally:
        if own:
            conn.close()


def create_behavior_state(payload: dict,
                          conn: sqlite3.Connection | None = None) -> dict:
    """Create one draft behavior state. Label whitelist, scope rules
    and the global-source whitelist are enforced here; a private
    guard must bind scope_owner_id and starts unauthorized — it
    never enters any context until explicitly authorized on
    approval (定稿 §8.2)."""
    reject_forbidden_inputs(payload)
    character_id = str(payload.get("character_id") or "")
    _require_human(character_id)
    label = str(payload.get("label") or "")
    if label not in BEHAVIOR_LABELS:
        raise JournalError(
            f"behavior label not in de-themed whitelist: {label!r}")
    scope = payload.get("scope") or "global"
    if scope not in BEHAVIOR_SCOPES:
        raise JournalError(f"bad behavior scope: {scope}")
    scope_owner_id = payload.get("scope_owner_id") or None
    source = str(payload.get("source") or "")
    if scope == "global":
        if scope_owner_id:
            raise JournalError("global behavior must not bind an owner")
        if source not in GLOBAL_BEHAVIOR_SOURCES:
            raise JournalError(
                "global behavior source not whitelisted "
                f"({source!r}); the private side can never derive "
                "global behavior")
    else:
        if not scope_owner_id:
            raise JournalError(
                "private_guard must bind scope_owner_id")
        if source not in PRIVATE_GUARD_SOURCES:
            raise JournalError(
                f"private_guard source not allowed: {source!r}")
    starts = parse_time(payload.get("starts_at"))
    ends = parse_time(payload.get("ends_at"))
    if starts and ends and ends <= starts:
        raise JournalError("ends_at must be after starts_at")
    behavior_id = str(payload.get("behavior_id") or
                      f"jb-{secrets.token_hex(8)}")
    now = _now_iso()
    own = conn is None
    conn = conn or _connect()
    try:
        conn.execute(
            "INSERT INTO character_behavior_state"
            " (behavior_id, event_id, character_id, scope,"
            "  scope_owner_id, label, source, status, authorized,"
            "  starts_at, ends_at, version, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'draft', 0, ?, ?, 1, ?, ?)",
            (behavior_id, payload.get("event_id") or None,
             character_id, scope, scope_owner_id, label, source,
             starts.isoformat() if starts else None,
             ends.isoformat() if ends else None, now, now))
        row = conn.execute(
            "SELECT * FROM character_behavior_state"
            " WHERE behavior_id = ?", (behavior_id,)).fetchone()
        result = dict(row)
        if own:
            conn.commit()
    except sqlite3.IntegrityError as e:
        raise JournalError(f"behavior state rejected: {e}") from e
    finally:
        if own:
            conn.close()
    return result


def list_behavior_states(event_id: str | None = None,
                         character_id: str | None = None) -> list[dict]:
    sql = "SELECT * FROM character_behavior_state WHERE 1 = 1"
    params: list = []
    if event_id:
        sql += " AND event_id = ?"
        params.append(event_id)
    if character_id:
        sql += " AND character_id = ?"
        params.append(character_id)
    sql += " ORDER BY created_at, behavior_id"
    with _connect() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def list_public_events(character_id: str | None = None,
                       status: str | None = None,
                       limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM character_public_journal WHERE 1 = 1"
    params: list = []
    if character_id:
        sql += " AND character_id = ?"
        params.append(character_id)
    if status:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY starts_at DESC, event_id LIMIT ?"
    params.append(max(1, min(int(limit), 500)))
    with _connect() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


# ------------------------------------------------------------------
# L1 deterministic consistency + review transitions
# ------------------------------------------------------------------

def _event_dates(event: dict) -> tuple:
    tz = ZoneInfo(event.get("timezone") or "UTC")
    start = parse_time(event["starts_at"]).astimezone(tz).date()
    end_dt = parse_time(event.get("ends_at"))
    end = end_dt.astimezone(tz).date() if end_dt else start
    return start, end


def _locations_differ(a: dict, b: dict) -> bool:
    """True only when a comparable language pair disagrees and no
    pair agrees (zh-only vs en-only rows are not comparable)."""
    pairs = [(a.get("location_zh"), b.get("location_zh")),
             (a.get("location_en"), b.get("location_en"))]
    comparable = [(x, y) for x, y in pairs if x and y]
    if not comparable:
        return False
    if any(x == y for x, y in comparable):
        return False
    return True


def consistency_conflicts(event: dict,
                          conn: sqlite3.Connection | None = None) -> list[str]:
    """Deterministic L1 checks against already-approved events of
    the same character (定稿 §8.4.3). Overlapping intervals
    conflict when they put the character in two places, OR when
    they share a consistency_group without a supersedes link —
    the group check applies even with no location or the same
    location (Gemini review P1-3: it previously returned early
    on missing location and never read the group at all).
    A supersedes link adjudicates the pair."""
    own = conn is None
    conn = conn or _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM character_public_journal"
            " WHERE character_id = ? AND status = 'approved'"
            " AND event_id <> ?",
            (event["character_id"], event["event_id"])).fetchall()
    finally:
        if own:
            conn.close()
    conflicts: list[str] = []
    start = parse_time(event["starts_at"])
    end = parse_time(event.get("ends_at")) or start
    d_start, d_end = _event_dates(event)
    group = event.get("consistency_group") or None
    for other in (dict(r) for r in rows):
        if event.get("supersedes_event_id") == other["event_id"] or \
                other.get("supersedes_event_id") == event["event_id"]:
            continue  # adjudicated: supersedes wins
        o_start = parse_time(other["starts_at"])
        o_end = parse_time(other.get("ends_at")) or o_start
        overlap = start <= o_end and o_start <= end
        od_start, od_end = _event_dates(other)
        same_day = d_start <= od_end and od_start <= d_end
        if not (overlap or same_day):
            continue
        if group and group == (other.get("consistency_group")
                               or None):
            conflicts.append(
                f"consistency_group conflict with approved event "
                f"{other['event_id']} (group {group}, no supersedes)")
        elif _locations_differ(event, other):
            loc = (event.get("location_zh")
                   or event.get("location_en") or "")
            other_loc = (other.get("location_zh")
                         or other.get("location_en") or "")
            conflicts.append(
                f"location conflict with approved event "
                f"{other['event_id']} ({other_loc} vs {loc})")
    return conflicts


def set_event_status(event_id: str, status: str,
                     approved_by: str | None = None,
                     authorize_private_guard: bool = False,
                     conn: sqlite3.Connection | None = None) -> dict:
    """Legal transitions only (review P1-4): draft -> approved /
    rejected; approved -> revoked; approved -> approved is a
    re-approve that re-syncs linked behavior authorization (so a
    private guard not authorized on first approval can still be
    authorized — or de-authorized — later). rejected / revoked
    are terminal: reviving one means a new event superseding it,
    never a silent re-approve with stale behavior state. Approval
    runs the L1 consistency check and refuses on conflict (status
    unchanged). Behavior rows linked to the event follow the same
    transition; a private guard becomes authorized only when the
    reviewer explicitly says so."""
    if status not in EVENT_STATUSES or status == "draft":
        raise JournalError(f"bad target status: {status}")
    own = conn is None
    conn = conn or _connect()
    try:
        row = conn.execute(
            "SELECT * FROM character_public_journal WHERE event_id = ?",
            (event_id,)).fetchone()
        if row is None:
            raise JournalError(f"journal event not found: {event_id}")
        event = dict(row)
        allowed = {"draft": {"approved", "rejected"},
                   "approved": {"approved", "revoked"},
                   "rejected": set(), "revoked": set()}
        if status not in allowed.get(event["status"], set()):
            raise JournalError(
                f"illegal journal transition: "
                f"{event['status']} -> {status}")
        if status == "approved":
            if event["event_level"] == "L2" and not approved_by:
                raise JournalError(
                    "L2 events require a named human reviewer "
                    "(approved_by)")
            conflicts = consistency_conflicts(event, conn=conn)
            if conflicts:
                raise JournalError(
                    "L1 consistency check failed: "
                    + "; ".join(conflicts))
        now = _now_iso()
        conn.execute(
            "UPDATE character_public_journal SET status = ?,"
            " approved_by = ?, approved_at = ?, updated_at = ?"
            " WHERE event_id = ?",
            (status, (approved_by or event.get("approved_by"))
             if status == "approved"
             else event.get("approved_by"),
             now if status == "approved" else event.get("approved_at"),
             now, event_id))
        if status == "approved":
            conn.execute(
                "UPDATE character_behavior_state SET status = 'approved',"
                " approved_by = ?, updated_at = ?,"
                " authorized = CASE WHEN scope = 'global' THEN 1"
                "                   WHEN ? THEN 1 ELSE 0 END"
                " WHERE event_id = ?",
                (approved_by, now,
                 1 if authorize_private_guard else 0, event_id))
        else:
            conn.execute(
                "UPDATE character_behavior_state SET status = ?,"
                " authorized = 0, updated_at = ? WHERE event_id = ?",
                (status, now, event_id))
        if own:
            conn.commit()
        row = conn.execute(
            "SELECT * FROM character_public_journal WHERE event_id = ?",
            (event_id,)).fetchone()
        result = dict(row) if row else None
    finally:
        if own:
            conn.close()
    return result


# ------------------------------------------------------------------
# Deterministic current-state machine
# ------------------------------------------------------------------

def _approved_events(character_id: str,
                     conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM character_public_journal"
        " WHERE character_id = ? AND status = 'approved'"
        " ORDER BY starts_at, approved_at, event_id",
        (character_id,)).fetchall()
    return [dict(r) for r in rows]


def _compute_state(character_id: str, at: datetime,
                   events: list[dict],
                   base: dict) -> dict:
    state = {
        "character_id": character_id,
        "location_zh": base.get("home_city_zh") or "",
        "location_en": base.get("home_city_en") or "",
        "activity_zh": base.get("routine_zh") or "",
        "activity_en": base.get("routine_en") or "",
        "source": "base",
        "event_id": None,
        "as_of": at.isoformat(),
    }
    # Superseded events are adjudicated away once the superseding
    # event has started (supersedes beats related, §8.4.3).
    superseded = {
        e["supersedes_event_id"] for e in events
        if e.get("supersedes_event_id")
        and parse_time(e["starts_at"]) <= at}
    live = [e for e in events
            if e["event_id"] not in superseded
            and parse_time(e["starts_at"]) <= at]
    # Two passes (Gemini review P1-3): expired events fold their
    # state_after_event in first (earliest-ending first, so the
    # latest-ending one wins), then still-in-effect events overlay
    # on top. A single start-ordered pass let an expired short
    # event overwrite a long event still in effect.
    expired = [e for e in live
               if parse_time(e.get("ends_at")) is not None
               and at > parse_time(e["ends_at"])]
    expired_ids = {id(e) for e in expired}
    in_effect = [e for e in live if id(e) not in expired_ids]
    expired.sort(key=lambda e: (parse_time(e["ends_at"]),
                                parse_time(e["starts_at"]),
                                e["event_id"]))
    for event in expired:
        try:
            after = json.loads(
                event.get("state_after_event_json") or "{}")
        except ValueError:
            after = {}
        if after:
            for key in _STATE_AFTER_KEYS:
                if after.get(key):
                    state[key] = after[key]
            state["source"] = "state_after_event"
            state["event_id"] = event["event_id"]
    for event in in_effect:
        if event.get("location_zh") or event.get("location_en"):
            state["location_zh"] = (event.get("location_zh")
                                    or state["location_zh"])
            state["location_en"] = (event.get("location_en")
                                    or state["location_en"])
        if event.get("public_text_zh") or event.get("public_text_en"):
            state["activity_zh"] = (event.get("public_text_zh")
                                    or state["activity_zh"])
            state["activity_en"] = (event.get("public_text_en")
                                    or state["activity_en"])
        state["source"] = "event"
        state["event_id"] = event["event_id"]
    return state


def current_state(character_id: str, at: datetime | None = None) -> dict:
    """base + approved events, deterministic recompute. Revoking an
    event rolls the state back on the next read; no LLM involved,
    no daily generation required (定稿 §8.4.3/§8.4.4)."""
    _require_character(character_id)
    at = at or _now()
    with _connect() as conn:
        base = get_base_state(character_id, conn=conn) or {}
        events = _approved_events(character_id, conn)
    return _compute_state(character_id, at, events, base)


# ------------------------------------------------------------------
# Disclosure + usage (per device x character x event)
# ------------------------------------------------------------------

def record_disclosure(device_id: str, character_id: str, event_id: str,
                      disclosed_version: int = 1,
                      disclosure_level: str = "public",
                      disclosure_source: str = "admin") -> dict:
    """Versioned disclosure record. Telling user A never discloses
    to user B: rows are keyed by device (定稿 §8.2/§8.3). Level is
    a closed enum; the default "public" grants nothing (it only
    records a public mention). A later "disclosed" grant upgrades
    an existing "public" row for the same version; a "public"
    record never downgrades a "disclosed" grant."""
    if disclosure_level not in DISCLOSURE_LEVELS:
        raise JournalError(
            f"bad disclosure_level: {disclosure_level!r}")
    now = _now_iso()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO journal_disclosure"
            " (device_id, character_id, event_id, disclosed_at,"
            "  disclosure_level, disclosed_version, disclosure_source)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (device_id, character_id, event_id,"
            "              disclosed_version) DO UPDATE SET"
            "  disclosure_level = 'disclosed',"
            "  disclosed_at = excluded.disclosed_at,"
            "  disclosure_source = excluded.disclosure_source"
            " WHERE journal_disclosure.disclosure_level <> 'disclosed'"
            "   AND excluded.disclosure_level = 'disclosed'",
            (device_id, character_id, event_id, now,
             disclosure_level, int(disclosed_version),
             disclosure_source))
        conn.commit()
        row = conn.execute(
            "SELECT * FROM journal_disclosure WHERE device_id = ?"
            " AND character_id = ? AND event_id = ?"
            " AND disclosed_version = ?",
            (device_id, character_id, event_id,
             int(disclosed_version))).fetchone()
    return dict(row)


def list_disclosures(device_id: str, character_id: str) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM journal_disclosure WHERE device_id = ?"
            " AND character_id = ? ORDER BY disclosed_at",
            (device_id, character_id)).fetchall()
    return [dict(r) for r in rows]


def record_usage(device_id: str, character_id: str, event_id: str,
                 letter_id: int | None = None,
                 text_kind: str = "public") -> bool:
    """Record that an event text was mentioned to this user, so it
    is not repeated to them. Public and disclosed mentions dedupe
    separately (text_kind): mentioning the public text must not
    block a later-granted disclosed text (Gemini review P1-1).
    This table never records anything private."""
    if text_kind not in DISCLOSURE_LEVELS:
        raise JournalError(f"bad text_kind: {text_kind!r}")
    with _connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO journal_usage"
            " (device_id, character_id, event_id, mentioned_at,"
            "  letter_id, text_kind) VALUES (?, ?, ?, ?, ?, ?)",
            (device_id, character_id, event_id, _now_iso(),
             letter_id, text_kind))
        conn.commit()
        return cur.rowcount > 0


def _tokens(text: str) -> set[str]:
    text = (text or "").lower()
    tokens = {w for w in re.findall(r"[a-z][a-z']+", text)
              if len(w) >= 4}
    cjk = re.findall(r"[一-鿿]", text)
    tokens.update(a + b for a, b in zip(cjk, cjk[1:]))
    return tokens


def reply_mentions_event(reply_text: str, event_text: str) -> bool:
    """Deterministic mention check for usage recording: a shared
    long fragment, or several shared content tokens."""
    reply_norm = re.sub(r"\s+", "", (reply_text or "").lower())
    event_norm = re.sub(r"\s+", "", (event_text or "").lower())
    if len(event_norm) >= 8:
        for i in range(0, len(event_norm) - 7, 4):
            if event_norm[i:i + 8] in reply_norm:
                return True
    shared = _tokens(reply_text) & _tokens(event_text)
    return len(shared) >= 3


# ------------------------------------------------------------------
# Reply-context selection (the ONLY journal read assembly may use)
# ------------------------------------------------------------------

def _behavior_labels_for(conn, device_id: str, character_id: str,
                         at: datetime) -> list[str]:
    """Global approved behavior (whitelisted sources only) + this
    user's authorized private guard. Another user's guard can
    never match: scope_owner_id must equal the current device
    (cross-user non-interference, 定稿 §8.2)."""
    rows = conn.execute(
        "SELECT * FROM character_behavior_state"
        " WHERE character_id = ? AND status = 'approved'"
        " AND authorized = 1"
        " AND ((scope = 'global' AND scope_owner_id IS NULL)"
        "      OR (scope = 'private_guard' AND scope_owner_id = ?))",
        (character_id, device_id)).fetchall()
    labels: list[str] = []
    for row in rows:
        item = dict(row)
        if item["label"] not in BEHAVIOR_LABELS:
            continue
        if item["scope"] == "global" and \
                item["source"] not in GLOBAL_BEHAVIOR_SOURCES:
            continue
        if item["scope"] == "private_guard" and \
                item["source"] not in PRIVATE_GUARD_SOURCES:
            continue
        start = parse_time(item.get("starts_at"))
        end = parse_time(item.get("ends_at"))
        if start and at < start:
            continue
        if end and at > end:
            continue
        if item["label"] not in labels:
            labels.append(item["label"])
    return labels


def select_journal_context(device_id: str, character_id: str,
                           stage: str, english: bool,
                           at: datetime | None = None) -> dict:
    """What reply assembly may know about the character's current
    life for THIS user: stage-filtered current state, at most one
    approved in-effect public event not yet mentioned to this user
    (disclosed text only when a disclosure row grants it to this
    device), and applicable de-themed behavior labels. Injection
    means "know", not "must announce" (定稿 §8.4.5)."""
    empty = {"text": "", "event_id": None, "event_text": "",
             "text_kind": None, "event_version": None,
             "behavior_labels": [], "state": None}
    if _is_ai_persona(character_id) or character_id not in BY_ID:
        return empty
    at = at or _now()
    stage_rank = STAGE_ORDER.get(stage, 0)
    with _connect() as conn:
        base = get_base_state(character_id, conn=conn) or {}
        events = _approved_events(character_id, conn)
        labels = _behavior_labels_for(conn, device_id, character_id, at)
        used = {(r[0], r[1]) for r in conn.execute(
            "SELECT event_id, text_kind FROM journal_usage"
            " WHERE device_id = ? AND character_id = ?",
            (device_id, character_id)).fetchall()}
        # Only a level='disclosed' row grants disclosed_text; a
        # 'public' mention record (or any legacy/hand-edited level)
        # grants nothing (review P1-2).
        disclosed = {(r[0], r[1]) for r in conn.execute(
            "SELECT event_id, disclosed_version FROM journal_disclosure"
            " WHERE device_id = ? AND character_id = ?"
            " AND disclosure_level = 'disclosed'",
            (device_id, character_id)).fetchall()}
    # Stage gate applies to the state too: an event this user has
    # not reached the disclose_stage for must not leak its location
    # through the derived current state.
    # An event with no public text and no disclosure grant for
    # this device is private-only for them: it must not move
    # their derived state either (that would leak its existence
    # and location through the state line).
    # Superseded is computed over ALL approved events that have
    # started, not just stage-visible ones (Gemini review P1-2):
    # a cancelled event must not resurface for a user who has not
    # reached the superseding event's disclose_stage, and must
    # never be chosen after the superseding one was mentioned.
    superseded = {
        e["supersedes_event_id"] for e in events
        if e.get("supersedes_event_id")
        and parse_time(e["starts_at"]) <= at}
    visible = [
        e for e in events
        if e["event_id"] not in superseded
        and STAGE_ORDER.get(e["disclose_stage"], 0) <= stage_rank
        and (e["public_text_zh"] or e["public_text_en"]
             or ((e["disclosed_text_zh"] or e["disclosed_text_en"])
                 and (e["event_id"], e["version"]) in disclosed))]
    state = _compute_state(character_id, at, visible, base)

    chosen = None
    chosen_text = ""
    chosen_kind = None
    in_effect = []
    for event in visible:
        start = parse_time(event["starts_at"])
        end = parse_time(event.get("ends_at"))
        if start > at or (end is not None and at > end):
            continue
        disclosed_text = (event["disclosed_text_en"] if english
                          else event["disclosed_text_zh"]) or \
            (event["disclosed_text_zh"] if english
             else event["disclosed_text_en"])
        public_text = (event["public_text_en"] if english
                       else event["public_text_zh"]) or \
            (event["public_text_zh"] if english
             else event["public_text_en"])
        if disclosed_text and \
                (event["event_id"], event["version"]) in disclosed:
            # Disclosed mention dedupes on its own kind; a prior
            # public mention does not block it, and once disclosed
            # was mentioned there is no fallback to public.
            if (event["event_id"], "disclosed") not in used:
                in_effect.append((event, disclosed_text, "disclosed"))
        elif public_text and \
                (event["event_id"], "public") not in used and \
                (event["event_id"], "disclosed") not in used:
            in_effect.append((event, public_text, "public"))
    if in_effect:
        in_effect.sort(key=lambda item: (item[0]["starts_at"],
                                         item[0]["event_id"]),
                       reverse=True)
        chosen, chosen_text, chosen_kind = in_effect[0]

    lines: list[str] = []
    location = state["location_en"] if english else state["location_zh"]
    activity = state["activity_en"] if english else state["activity_zh"]
    if english:
        lines.append(
            "[My current life — official journal] "
            f"Where I am now: {location}. {activity} "
            "This is what you know; you do not have to announce it. "
            "If asked about your recent life, answer from this and "
            "do not invent anything beyond it. If asked about "
            "something you are not ready to share, say so plainly "
            "instead of claiming everything is fine.")
        if chosen:
            lines.append(
                f"One recent thing you may mention naturally if it "
                f"fits (do not force it, do not repeat it in later "
                f"letters): {chosen_text}")
        if labels:
            tone = "; ".join(BEHAVIOR_LABELS[l][1] for l in labels)
            lines.append(
                f"[Tone only] Lately you come across as: {tone}. "
                "This shapes tone only; it is not a fact to cite, "
                "and never explain or hint at any reason behind it.")
    else:
        lines.append(
            "【我现在的近况（官方日志）】"
            f"我现在在{location}。{activity}"
            "这是你知道的事，不必主动播报；对方问起近况时按这个回答，"
            "不要编造之外的近况。问到还没准备好讲的事，就坦然说还没"
            "准备好讲，不要编造「一切顺利」。")
        if chosen:
            lines.append(
                f"最近有一件事，合适时可以自然提一句（不要硬塞，"
                f"之后不要重复念叨）：{chosen_text}")
        if labels:
            tone = "；".join(BEHAVIOR_LABELS[l][0] for l in labels)
            lines.append(
                f"【仅口吻】最近你的状态口吻：{tone}。"
                "这只影响表达口吻，不是事实依据；不要解释或暗示背后的"
                "任何原因。")
    return {"text": "\n".join(lines),
            "event_id": chosen["event_id"] if chosen else None,
            "event_text": chosen_text,
            "text_kind": chosen_kind,
            "event_version": chosen["version"] if chosen else None,
            "behavior_labels": labels,
            "state": state}


# ------------------------------------------------------------------
# Account deletion / device merge coverage
# ------------------------------------------------------------------

def delete_device_journal_data(conn: sqlite3.Connection,
                               device_id: str) -> dict[str, int]:
    """Per-device journal rows die with the account: disclosure,
    usage, and private guards bound to this owner. Character-global
    public journal / base state / global behavior stay (they are
    not the user's data). Runs inside the caller's transaction;
    because account deletion is tombstone-replayed, a backup
    restore cannot resurrect these rows either."""
    counts: dict[str, int] = {}
    for table, where in (
            ("journal_disclosure", "device_id = ?"),
            ("journal_usage", "device_id = ?"),
            ("character_behavior_state",
             "scope = 'private_guard' AND scope_owner_id = ?")):
        if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = ?", (table,)).fetchone():
            cur = conn.execute(
                f"DELETE FROM {table} WHERE {where}", (device_id,))
            counts[table] = cur.rowcount
    return counts


def merge_device_journal_data(conn: sqlite3.Connection,
                              source_device_id: str,
                              target_device_id: str) -> dict[str, int]:
    """Disclosure/usage/private-guard ownership follows the merged
    account. Conflicts keep the target row (already told / already
    mentioned wins, so nothing gets repeated)."""
    counts = {"journal_disclosure_moved": 0, "journal_usage_moved": 0,
              "private_guard_moved": 0}
    if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table'"
            " AND name = 'journal_disclosure'").fetchone():
        return counts
    cur = conn.execute(
        "INSERT OR IGNORE INTO journal_disclosure"
        " (device_id, character_id, event_id, disclosed_at,"
        "  disclosure_level, disclosed_version, disclosure_source)"
        " SELECT ?, character_id, event_id, disclosed_at,"
        "  disclosure_level, disclosed_version, disclosure_source"
        " FROM journal_disclosure WHERE device_id = ?",
        (target_device_id, source_device_id))
    counts["journal_disclosure_moved"] = cur.rowcount
    # Upgrade, never downgrade (Gemini review P1-1): if the target
    # only had a public mention row and the source had a disclosed
    # grant for the same version, the grant follows the account.
    conn.execute(
        "UPDATE journal_disclosure SET disclosure_level = 'disclosed',"
        " disclosed_at = (SELECT s.disclosed_at"
        "                 FROM journal_disclosure s"
        "                 WHERE s.device_id = ?"
        "                   AND s.character_id ="
        "                       journal_disclosure.character_id"
        "                   AND s.event_id ="
        "                       journal_disclosure.event_id"
        "                   AND s.disclosed_version ="
        "                       journal_disclosure.disclosed_version"
        "                   AND s.disclosure_level = 'disclosed'),"
        " disclosure_source = (SELECT s.disclosure_source"
        "                 FROM journal_disclosure s"
        "                 WHERE s.device_id = ?"
        "                   AND s.character_id ="
        "                       journal_disclosure.character_id"
        "                   AND s.event_id ="
        "                       journal_disclosure.event_id"
        "                   AND s.disclosed_version ="
        "                       journal_disclosure.disclosed_version"
        "                   AND s.disclosure_level = 'disclosed')"
        " WHERE device_id = ?"
        "   AND disclosure_level <> 'disclosed'"
        "   AND EXISTS (SELECT 1 FROM journal_disclosure s"
        "               WHERE s.device_id = ?"
        "                 AND s.character_id ="
        "                     journal_disclosure.character_id"
        "                 AND s.event_id ="
        "                     journal_disclosure.event_id"
        "                 AND s.disclosed_version ="
        "                     journal_disclosure.disclosed_version"
        "                 AND s.disclosure_level = 'disclosed')",
        (source_device_id, source_device_id, target_device_id,
         source_device_id))
    conn.execute("DELETE FROM journal_disclosure WHERE device_id = ?",
                 (source_device_id,))
    cur = conn.execute(
        "INSERT OR IGNORE INTO journal_usage"
        " (device_id, character_id, event_id, mentioned_at, letter_id,"
        "  text_kind)"
        " SELECT ?, character_id, event_id, mentioned_at, letter_id,"
        "  text_kind"
        " FROM journal_usage WHERE device_id = ?",
        (target_device_id, source_device_id))
    counts["journal_usage_moved"] = cur.rowcount
    conn.execute("DELETE FROM journal_usage WHERE device_id = ?",
                 (source_device_id,))
    cur = conn.execute(
        "UPDATE character_behavior_state SET scope_owner_id = ?"
        " WHERE scope = 'private_guard' AND scope_owner_id = ?",
        (target_device_id, source_device_id))
    counts["private_guard_moved"] = cur.rowcount
    return counts
